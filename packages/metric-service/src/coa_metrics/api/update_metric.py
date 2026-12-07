# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Update Metric Lambda handler.

PUT /namespaces/{namespaceId}/metrics/{name} → 200 OK

Full replacement of metric definition (not partial update), except that an
omitted ``ontologyConcepts`` keeps the stored concepts (only ``[]`` clears them).
A body with no ``fragment`` over a stored fragment metric would turn it into raw SQL: that is refused 409
``kind_mismatch``, changing nothing, unless the request sends ``?view=models`` (it knows metrics have kinds).
Flow: validate → check exists → write through the one writer (``metric_writer``) → emit the event and re-embed
(best-effort, within the publish deadline).
A metric only main wrote is migrated to a governed metric by its first edit (migrate-on-edit).
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import structlog
from coa_common.governed_model.refusals import ModelError
from coa_common.logging import setup_logging
from coa_common.response import api_response, get_caller_identity
from coa_control_plane_server.models.update_metric_request_content import (
    UpdateMetricRequestContent,
)

from coa_metrics import metric_grant, metric_reader, publication
from coa_metrics.api import main_writer
from coa_metrics.api.contract import check_metric_label, check_metric_name, normalize_label_member
from coa_metrics.api.create_metric import (
    EXPRESSION_IGNORED,
    _validate_soft,
    build_metric_definition,
    exact_fragment_error,
    fragment_wins,
    metric_response,
    parse_json_body,
    split_blocking_findings,
    unread_number_notes,
    validate_request,
)
from coa_metrics.api.definition_refusals import refusal_response
from coa_metrics.api.schema_visibility import visibility_from_event
from coa_metrics.lookups import DataSourceLookup
from coa_metrics.neptune_client import MetricDefinition, MetricNeptuneClient
from coa_metrics.opensearch_client import MetricOpenSearchClient
from coa_metrics.publication import eventbridge_client as _get_eventbridge
from coa_metrics.source_status import (
    SourceValidationUnavailableError,
    build_validation_lookup,
    check_source_approved,
    check_source_table_exists,
)

if TYPE_CHECKING:
    from coa_metrics.api.metric_writer import MetricWriter

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

_neptune: MetricNeptuneClient | None = None
_opensearch: MetricOpenSearchClient | None = None


def _get_neptune() -> MetricNeptuneClient:
    global _neptune  # noqa: PLW0603
    if _neptune is None:
        _neptune = MetricNeptuneClient()
    return _neptune


def _get_opensearch() -> MetricOpenSearchClient:
    global _opensearch  # noqa: PLW0603
    if _opensearch is None:
        _opensearch = MetricOpenSearchClient()
    return _opensearch


def _writer(namespace: str) -> MetricWriter:
    return main_writer.for_namespace(namespace)


def kind_mismatch(name: str) -> dict[str, str]:
    """The 409 body for a body that would turn the stored fragment metric ``name`` into raw SQL without opting in."""
    return {
        "code": "kind_mismatch",
        "message": (
            f"Metric '{name}' is stored as a fragment metric, and this body sends no fragment, so it would become a "
            "raw SQL metric. Send its fragment to keep it a fragment metric, or send the request with ?view=models "
            "to convert it to raw SQL."
        ),
    }


def _replaceable_existing(
    event: dict[str, Any], namespace: str, name: str, writer: MetricWriter, request: UpdateMetricRequestContent
) -> tuple[MetricDefinition, list[dict[str, Any]]] | dict[str, Any]:
    """The stored metric the request may replace and main's subject as read, or the response that refuses it.

    After ``metric_grant.guarded`` refuses a write outside the grant (403), the refusals run in order: an unknown
    ``view`` (400), the grant's refusal, a metric the caller may not read or that does not exist (404), and a body
    with no ``fragment`` over a stored fragment metric without ``view=models`` (409 ``kind_mismatch``): a v0.3.11
    client's PUT never silently turns a fragment metric it cannot see into raw SQL.

    A governed metric is read from its envelope; one only main wrote from its metric-store subject, which the update
    is then guarded on (``MetricWriter.stored``).
    """
    try:
        view = metric_reader.parse_view((event.get("queryStringParameters") or {}).get("view"))
        grant = metric_grant.for_caller(event, namespace, "UpdateMetric")
    except metric_reader.ViewError as exc:
        return api_response(400, {"message": str(exc)})
    except metric_grant.GrantRefusedError as refused:
        return refused.response
    existing, snapshot = writer.stored(name) if grant.permits(name) else (None, [])
    if existing is None:
        return api_response(404, {"message": "Metric not found in namespace"})
    if existing.fragment is not None and request.fragment is None and view is not metric_reader.View.MODELS:
        return api_response(409, kind_mismatch(name))
    return existing, snapshot


@metric_grant.guarded("UpdateMetric")
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler for PUT /namespaces/{ns}/metrics/{name}."""
    namespace = event.get("pathParameters", {}).get("namespaceId", "")
    name = event.get("pathParameters", {}).get("name", "")
    caller = get_caller_identity(event)
    logger.info("update_metric", namespace=namespace, name=name, caller=caller)

    if not name:
        return api_response(400, {"message": "Metric name is required in path"})
    name_error = check_metric_name(name)
    if name_error:
        return api_response(400, {"message": name_error})

    body, rejection = parse_json_body(event)
    if rejection is not None:
        return rejection

    exact_error = exact_fragment_error(event.get("body"))
    if exact_error:
        return refusal_response(exact_error)

    # Validate via Smithy-generated Pydantic model. The label is NFC-normalized
    # first so its length is counted the way it is stored.
    normalize_label_member(body)
    request = validate_request(body, UpdateMetricRequestContent)
    if not isinstance(request, UpdateMetricRequestContent):
        return request
    label_error = check_metric_label(request.label)
    if label_error:
        return api_response(400, {"message": label_error})

    # Check metric exists. A metric the grant denies is a missing one: not read, not changed.
    try:
        writer = _writer(namespace)
        read = _replaceable_existing(event, namespace, name, writer, request)
    except Exception as exc:  # the store or the sources registry did not answer: nothing was written
        logger.warning("metric_catalog_unavailable", error=type(exc).__name__)
        return api_response(503, {"message": "The metric catalog is unavailable; retry later"})
    if isinstance(read, dict):
        return read
    existing, snapshot = read

    try:
        request, ignored = fragment_wins(request)
        converted = existing.fragment is not None and request.fragment is None
        metric = _build_updated_metric(request, name, caller, existing)
    except ValueError as exc:
        return refusal_response(exc)

    data_source_lookup, rejection = _enforce_source(namespace, metric)
    if rejection is not None:
        return rejection

    # Validation findings — block only on the SQL syntax + shape checks
    # (BLOCKING_CHECKS), matching create and the serve firewall.
    # Block by check name, not severity, so an ERROR-severity metadata check
    # (e.g. table_reference on provable absence) does not 400 here — it has its
    # own dedicated gate (check_source_table_exists).
    # _validate_soft surfaces the check name under the "field" key.
    findings = _validate_soft(request, namespace, data_source_lookup=data_source_lookup)
    blocking, warnings = split_blocking_findings(findings)
    if blocking:
        return api_response(400, {"message": blocking[0]["message"], "errors": blocking})

    _resolve_ontology_concepts(namespace, metric, request.ontology_concepts)

    try:
        writer.save(metric, caller, snapshot)
    except ModelError as error:
        return api_response(*main_writer.refusal(error, name, namespace))
    except main_writer.WriterUnavailableError:
        return api_response(503, {"message": "The metric catalog is unavailable; retry later"})
    except Exception as exc:
        logger.exception("neptune_update_failed", error=str(exc))
        return api_response(500, {"message": "Internal server error"})

    _publish(namespace, name, metric)
    notes = [*warnings, *_notes(converted, ignored), *unread_number_notes(metric.fragment)]
    return metric_response(200, metric, notes, visibility_from_event(event), writer=writer)


RAW_SQL_CONVERSION = {
    "field": "raw_sql_conversion",
    "message": (
        "The metric is now a raw SQL metric: the body sent an expression and no fragment with ?view=models, so the "
        "fragment was removed. Send the fragment to keep a fragment metric."
    ),
    "severity": "WARNING",
}


def _notes(converted: bool, ignored: bool) -> list[dict[str, str]]:
    """The update's own warnings: the fragment turned into raw SQL, or an expression beside the fragment ignored."""
    return [*([RAW_SQL_CONVERSION] if converted else []), *([EXPRESSION_IGNORED] if ignored else [])]


def _enforce_source(namespace: str, metric: MetricDefinition) -> tuple[DataSourceLookup | None, dict[str, Any] | None]:
    """Enforce an APPROVED source and an existing sourceTable — hard 400s, matching the UI's filter.

    Returns the catalog lookup built for the table check (reused by soft validation) and
    the 400/503 response when the source is refused or cannot be validated. Kept separate
    from create's stage so it resolves this module's source checks and clients.
    """
    data_source_lookup = None
    try:
        source_error = check_source_approved(namespace, metric.data_source_id)
        if source_error is None:
            data_source_lookup = build_validation_lookup(namespace)
            source_error = check_source_table_exists(
                namespace,
                metric.data_source_id,
                metric.source_table,
                data_source_lookup=data_source_lookup,
            )
    except SourceValidationUnavailableError as exc:
        logger.error("source_validation_unavailable", namespace=namespace, error=str(exc))
        return data_source_lookup, api_response(
            503, {"message": "Data source validation is unavailable — try again later"}
        )
    if source_error:
        return data_source_lookup, api_response(400, {"message": source_error})
    return data_source_lookup, None


def _resolve_ontology_concepts(namespace: str, metric: MetricDefinition, requested: list[str] | None) -> None:
    """Resolve the request's ontology concept names to full URIs in place (best-effort).

    Concepts kept from the stored metric (the request omitted the field) are already resolved.
    """
    if requested and metric.ontology_concepts:
        try:
            metric.ontology_concepts = _get_neptune().resolve_class_uris(namespace, metric.ontology_concepts)
        except Exception as exc:
            logger.warning("ontology_concept_resolution_failed", error=str(exc))


def _publish(namespace: str, name: str, metric: MetricDefinition) -> None:
    """Announce the updated metric (UPDATE), then re-embed it, within one publish deadline."""
    until = publication.deadline()
    detail = {"dataSourceId": metric.data_source_id, "sourceTable": metric.source_table}
    publication.announce(
        _get_eventbridge(), namespace, [publication.event_entry(namespace, "UPDATE", name, **detail)], until
    )
    _get_opensearch().embed_metrics(namespace, [metric], until)


def _build_updated_metric(
    request: UpdateMetricRequestContent,
    name: str,
    caller: str,
    existing: MetricDefinition,
) -> MetricDefinition:
    """Refuse a blank SQL definition or source table returned by a schema-withheld read."""
    if not request.source_table.strip():
        raise ValueError("sourceTable must not be blank")
    if request.expression and any(not d.expression.strip() for d in request.expression.dialects):
        raise ValueError("expression must contain at least one non-blank SQL dialect")
    return build_metric_definition(request, name, caller, existing)
