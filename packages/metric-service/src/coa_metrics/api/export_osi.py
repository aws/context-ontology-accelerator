# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export OSI Lambda handler.

GET /namespaces/{namespaceId}/export-osi → 200 OK

Returns the YAML inline, or writes it to S3 and returns a pre-signed download URL.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from typing import Any

import structlog
from coa_common import resolve_region
from coa_common.logging import setup_logging
from coa_common.response import api_response
from coa_common.s3 import regional_s3_client
from coa_control_plane_server.models.export_format import ExportFormat

from coa_metrics import export_report, governed_store, metric_grant
from coa_metrics.api.contract import EXPORT_NAMES_MAX_ITEMS, check_metric_name_list
from coa_metrics.api.fragment_mapping import fragment_to_dict
from coa_metrics.api.schema_visibility import visibility_from_event
from coa_metrics.data_grant import definition_readable
from coa_metrics.neptune_client import (
    MetricDefinition,
    MetricNeptuneClient,
)
from coa_metrics.osi_parser import (
    OsiAiContext,
    OsiCustomExtension,
    OsiDataset,
    OsiDialectExpression,
    OsiDocument,
    OsiMetric,
    internal_dialect_to_osi,
    serialize_osi_yaml,
)

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)


_neptune: MetricNeptuneClient | None = None


def _get_neptune() -> MetricNeptuneClient:
    global _neptune  # noqa: PLW0603
    if _neptune is None:
        _neptune = MetricNeptuneClient()
    return _neptune


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler for GET /namespaces/{ns}/export-osi."""
    namespace = event.get("pathParameters", {}).get("namespaceId", "")
    query_params = event.get("queryStringParameters") or {}
    export_format = query_params.get("format", "inline")

    # API Gateway REST APIs deliver a repeated query param (?names=a&names=b)
    # via multiValueQueryStringParameters, not queryStringParameters (which
    # only keeps the last occurrence). Omitting `names` exports every metric.
    multi_value_params = event.get("multiValueQueryStringParameters") or {}
    names = multi_value_params.get("names") or None

    logger.info("export_osi_start", namespace=namespace, format=export_format, names=names)

    request_error = _request_error(namespace, names, export_format)
    if request_error:
        return api_response(400, {"message": request_error})

    # Fetch metrics from Neptune. get_metrics_bulk() issues a single SPARQL
    # round-trip for every matching metric (vs. list_metrics()'s N+1 —  one
    # query per metric), which is what previously caused API Gateway 29s
    # timeouts on namespaces with 100+ metrics. Passing `names` scopes the
    # single query to just that subset; omitting it fetches everything.
    try:
        grant = metric_grant.for_caller(event, namespace, "ExportOsi")
    except metric_grant.GrantRefusedError as refused:
        return refused.response

    neptune = _get_neptune()
    try:
        metrics = _read_exported(neptune, grant, names)
    except Exception as exc:
        logger.exception("neptune_list_failed", error=str(exc))
        return api_response(500, {"message": "Failed to retrieve metrics"})

    if not metrics:
        message = "No matching metrics found in namespace" if names else "No metrics found in namespace"
        return api_response(404, {"message": message})
    metrics = shown_to(event, grant, metrics)

    osi_doc = _build_osi_document(metrics)
    report = _export_report(namespace, grant, names, osi_doc)

    try:
        yaml_content = serialize_osi_yaml(osi_doc)
    except Exception as exc:
        logger.exception(
            "osi_serialization_failed",
            namespace=namespace,
            metrics_count=len(metrics),
            error=str(exc),
        )
        return api_response(500, {"message": "Failed to serialize OSI export"})

    logger.info(
        "export_osi_complete",
        namespace=namespace,
        metrics_exported=len(metrics),
        datasets_exported=len(osi_doc.datasets),
        format=export_format,
    )

    if export_format == ExportFormat.S3:
        result = _write_to_s3(namespace, yaml_content)
        if result is None:
            return api_response(500, {"message": "Failed to write export to S3"})
        return api_response(200, {**result, **report})

    return api_response(200, {"content": yaml_content, **report})


def _export_report(
    namespace: str, grant: metric_grant.MetricGrant, names: list[str] | None, osi_doc: OsiDocument
) -> dict[str, Any]:
    """Beside the file: the namespace's objects it doesn't hold, and how many the grant hides (B3).

    A named request reports only copies of the selected metrics that its file cannot carry.
    """
    carried = {f"metric:{m.name}" for m in osi_doc.metrics}
    return export_report.read_or_unknown(namespace, grant).metric_store_report(carried, scoped=bool(names))


# ── Helpers ─────────────────────────────────────────────────────────────


def _request_error(namespace: str, names: list[str] | None, export_format: str) -> str | None:
    """The message of the first contract violation in the request, if any."""
    if not namespace:
        return "namespaceId is required"
    if names is not None:
        names_error = check_metric_name_list(names, "names", max_items=EXPORT_NAMES_MAX_ITEMS)
        if names_error:
            return names_error
    if export_format not in (ExportFormat.INLINE, ExportFormat.S3):
        return f"Invalid format. Must be '{ExportFormat.INLINE}' or '{ExportFormat.S3}'."
    return None


def _read_exported(
    neptune: MetricNeptuneClient, grant: metric_grant.MetricGrant, names: list[str] | None
) -> list[MetricDefinition]:
    """The metrics to export: the requested (or every) metric the caller may read.

    Scoped by a grant, the read asks for the readable names only, so a denied name is never read, exactly as a
    made-up one. An empty scope reads nothing (``names=[]`` would mean every metric).
    """
    readable = grant.readable_names
    if readable is None:
        found = neptune.get_metrics_bulk(grant.namespace, names=names) + _fragments(grant.namespace, names)
        return grant.screen(sorted(found, key=lambda m: m.name))
    readable_set = set(readable)
    scope = readable if names is None else [n for n in names if n in readable_set]
    found = neptune.get_metrics_bulk(grant.namespace, names=scope) + _fragments(grant.namespace, scope) if scope else []
    return sorted(found, key=lambda m: m.name)


def _fragments(namespace: str, names: list[str] | None) -> list[MetricDefinition]:
    """The governed fragment metrics, which OSI 1.0 carries in COA's vendor extension."""
    return governed_store.fragment_definitions(namespace, names)


def shown_to(
    event: dict[str, Any], grant: metric_grant.MetricGrant, metrics: list[MetricDefinition]
) -> list[MetricDefinition]:
    """``metrics`` as the caller may read them: schema withheld by its schema rights and by its data grant.

    The export routes need ``viewSource``; it is withheld without it anyway, as GetMetric does. A definition over a
    table or column the caller's data grant denies is withheld the same way; ontology concepts need ``viewOntology``.
    """
    visibility = visibility_from_event(event)
    profile = grant.data_profile
    shown = [
        m if visibility.source and definition_readable(_read_shape(m), profile) else _without_source_schema(m)
        for m in metrics
    ]
    return shown if visibility.ontology else [replace(m, ontology_concepts=[]) for m in shown]


def _read_shape(metric: MetricDefinition) -> dict[str, Any]:
    """The tables ``metric``'s definition reads, in the read shape ``definition_readable`` takes."""
    if metric.fragment is not None:
        return {"fragment": {"sourceTable": metric.source_table, "spec": fragment_to_dict(metric.fragment)}}
    dialects = [{"dialect": d.dialect, "expression": d.expression} for d in metric.expression_dialects]
    return {"sourceTable": metric.source_table, "expression": {"dialects": dialects}}


def _without_source_schema(metric: MetricDefinition) -> MetricDefinition:
    """``metric`` without what names source schema: its SQL, its source table and its fragment."""
    return replace(metric, expression_dialects=[], source_table="", fragment=None)


def _build_osi_document(metrics: list[MetricDefinition]) -> OsiDocument:
    """Build an OSI document from internal metric definitions."""
    osi_metrics: list[OsiMetric] = []
    datasets_seen: dict[str, OsiDataset] = {}

    for metric in metrics:
        dataset_key = metric.source_table or metric.data_source_id
        if dataset_key and dataset_key not in datasets_seen:
            short_name = dataset_key.rsplit(".", 1)[-1] if "." in dataset_key else dataset_key
            datasets_seen[dataset_key] = OsiDataset(
                name=short_name,
                source=dataset_key,
                data_source_id=metric.data_source_id,
            )

        osi_metric = _metric_to_osi(metric)
        osi_metrics.append(osi_metric)

    return OsiDocument(
        datasets=list(datasets_seen.values()),
        metrics=osi_metrics,
    )


def _metric_to_osi(metric: MetricDefinition) -> OsiMetric:
    """Convert an internal MetricDefinition to OSI format."""
    osi_dialects: list[OsiDialectExpression] = []
    for d in metric.expression_dialects:
        try:
            osi_dialect = internal_dialect_to_osi(d.dialect)
        except ValueError:
            # Unknown dialect — use uppercase as-is
            osi_dialect = d.dialect.upper()
        osi_dialects.append(OsiDialectExpression(dialect=osi_dialect, expression=d.expression))

    osi_ai_context: OsiAiContext | None = None
    if metric.ai_context and (
        metric.ai_context.synonyms or metric.ai_context.instructions or metric.ai_context.examples
    ):
        osi_ai_context = OsiAiContext(
            synonyms=metric.ai_context.synonyms,
            instructions=metric.ai_context.instructions,
            examples=metric.ai_context.examples,
        )

    custom_ext = OsiCustomExtension(
        data_source_id=metric.data_source_id,
        source_table=metric.source_table,
        unit=metric.unit or "",
        return_type=metric.return_type or "",
        time_dimension=(metric.default_time_grain or "").lower(),
        ontology_concepts=metric.ontology_concepts,
        defined_by=metric.defined_by or "",
        effective_from=metric.effective_from or "",
        fragment=metric.fragment.to_dict() if metric.fragment else None,
        label=metric.label,
    )

    return OsiMetric(
        name=metric.name,
        description=metric.description,
        expression=osi_dialects,
        ai_context=osi_ai_context,
        custom_extensions=custom_ext,
    )


PRESIGN_EXPIRY_SECONDS = 900  # 15 minutes

_s3_client: Any = None


def _get_s3_client() -> Any:
    global _s3_client  # noqa: PLW0603
    if _s3_client is None:
        _s3_client = regional_s3_client(resolve_region())
    return _s3_client


def _write_to_s3(
    namespace: str, yaml_content: str, filename: str = "metrics.osi.yaml", content_type: str = "application/x-yaml"
) -> dict[str, Any] | None:
    """Write a document to S3 and return a pre-signed download URL."""
    bucket_name = os.environ.get("OSI_BUCKET_NAME", "")
    if not bucket_name:
        logger.error("OSI_BUCKET_NAME not configured")
        return None

    export_id = str(uuid.uuid4())
    s3_key = f"{namespace}/exports/{export_id}/{filename}"

    try:
        s3_client = _get_s3_client()
        s3_client.put_object(
            Bucket=bucket_name,
            Key=s3_key,
            Body=yaml_content.encode("utf-8"),
            ContentType=content_type,
        )

        download_url = s3_client.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket_name, "Key": s3_key},
            ExpiresIn=PRESIGN_EXPIRY_SECONDS,
        )
    except Exception as exc:
        logger.exception("s3_export_failed", error=str(exc))
        return None

    logger.info("export_written_to_s3", s3_key=s3_key, expires_in=PRESIGN_EXPIRY_SECONDS)

    return {
        "downloadUrl": download_url,
        "expiresIn": PRESIGN_EXPIRY_SECONDS,
    }
