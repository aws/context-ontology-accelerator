# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Import OSI Lambda handler.

POST /namespaces/{namespaceId}/import-osi → 200 OK (sync) or 202 Accepted (async)

An import with at least one metric returns 202 + jobId (poll
GET /namespaces/{namespaceId}/import-jobs/{jobId}); an empty import, or one with
no queue configured, is processed synchronously and returns 200.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import boto3
import structlog
from botocore.exceptions import BotoCoreError, ClientError
from coa_common.fragment_contract import (
    FragmentSpec,
    body_shape_error,
    ignored_bounds,
    structural_errors,
    unread_numbers,
    without_null_defaults,
)
from coa_common.governed_model.refusals import ModelError
from coa_common.idempotency import idempotent
from coa_common.logging import setup_logging
from coa_common.response import api_response, get_caller_identity
from coa_control_plane_server.models.fragment_spec import (  # type: ignore[import-untyped]
    FragmentSpec as WireFragmentSpec,
)
from pydantic import ValidationError

from coa_metrics import metric_grant, publication
from coa_metrics.api import import_job_store, main_writer
from coa_metrics.api.contract import (
    IMPORT_CONTENT_MAX_LENGTH,
    IMPORT_S3_KEY_MAX_LENGTH,
    check_metric_definition,
    normalize_metric_label,
)
from coa_metrics.api.fragment_mapping import fragment_to_dict
from coa_metrics.api.import_s3_key import (
    IMPORT_S3_KEY_SCOPE_ERROR,
    is_callers_upload,
    is_immutable_version,
    upload_owner,
)
from coa_metrics.data_source_lookup_factory import build_data_source_lookup
from coa_metrics.dataset_resolver import resolve_datasets
from coa_metrics.lookups import ColumnMetadata, DataSourceLookup
from coa_metrics.neptune_client import (
    MetricAiContext,
    MetricDefinition,
    MetricDialect,
    MetricNeptuneClient,
)
from coa_metrics.opensearch_client import MetricOpenSearchClient
from coa_metrics.osi_parser import (
    MAX_SQL_EXPRESSION_LENGTH,
    OsiMetric,
    osi_dialect_to_internal,
    parse_osi_yaml,
)
from coa_metrics.source_status import (
    SourceValidationUnavailableError,
    check_source_approved,
    check_source_table_exists,
    permissive_lookup_enabled,
)
from coa_metrics.validator import check_data_modifying, check_select_shape, check_tier1_execution_shape

if TYPE_CHECKING:
    from coa_metrics.api.metric_writer import MetricWriter

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

# Imports above this threshold are processed asynchronously via SQS. 0 sends every
# non-empty import async: the first embed on a cold container can take ~25s, close
# to the ~29s API Gateway integration timeout, and the cost is per container rather
# than per metric, so no non-zero count threshold bounds it.
SYNC_THRESHOLD = 0

# Client-facing text for failures whose underlying cause (a DynamoDB, Neptune,
# OpenSearch or catalog error) is logged but never returned: exception messages
# carry ARNs, endpoints, account IDs and table names.
SOURCE_LOOKUP_UNAVAILABLE_MESSAGE = "data source lookup unavailable"
_WARN_LOOKUP_FAILED = "Metric '{name}': lookup failed — internal error, retry the import"
_WARN_WRITE_FAILED = "Metric '{name}': write failed — internal error, retry the import"
_WARN_INDEXING_DELAYED = "Metric '{name}': search indexing delayed — saved, but may not appear in search yet"
_IMPORT_QUEUE_URL = os.environ.get("IMPORT_QUEUE_URL", "")
_sqs_client: Any = None


def _get_sqs() -> Any:
    global _sqs_client  # noqa: PLW0603
    if _sqs_client is None:
        _sqs_client = boto3.client("sqs", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    return _sqs_client


_neptune: MetricNeptuneClient | None = None
_opensearch: MetricOpenSearchClient | None = None
_lookups: dict[str, DataSourceLookup] = {}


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


def _get_lookup(namespace: str) -> DataSourceLookup:
    """Get or build the data source lookup for a namespace.

    Per-namespace cache prevents cross-namespace data leakage.

    Fail-closed: if the SMUS-backed lookup cannot be built, the import
    is rejected instead of silently accepting every data source reference.
    The permissive fallback only applies when ``ALLOW_PERMISSIVE_SOURCE_LOOKUP``
    is explicitly enabled (dev/testing), and logs a WARNING when active.

    Raises:
        SourceValidationUnavailableError: Lookup unavailable and permissive
            mode not enabled — callers map this to a 5xx / failed job.
    """
    if namespace not in _lookups:
        try:
            lookup = build_data_source_lookup(namespace)
            if lookup:
                _lookups[namespace] = lookup
                return _lookups[namespace]
            logger.warning("data_source_lookup_not_configured", namespace=namespace)
        except Exception as exc:
            # The underlying error stays in the log: this exception's message
            # can reach a stored import job, which callers read back.
            logger.warning("data_source_lookup_init_failed", namespace=namespace, error=str(exc), exc_info=True)
        if not permissive_lookup_enabled():
            raise SourceValidationUnavailableError(SOURCE_LOOKUP_UNAVAILABLE_MESSAGE)
        logger.warning(
            "permissive_source_lookup_active",
            namespace=namespace,
            detail="data source references NOT validated — dev/testing mode",
        )
        _lookups[namespace] = _PermissiveLookup()
    return _lookups[namespace]


class _PermissiveLookup(DataSourceLookup):
    """Fallback lookup that accepts all data sources (dev/testing only)."""

    def data_source_exists(self, data_source_id: str) -> bool:
        return True

    def table_exists(self, data_source_id: str, table_name: str) -> bool:
        return True

    def get_table_columns(self, data_source_id: str, table_name: str) -> list[ColumnMetadata] | None:
        return None


_s3_client: Any = None


def _get_s3_client() -> Any:
    global _s3_client  # noqa: PLW0603
    if _s3_client is None:
        _s3_client = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    return _s3_client


def _get_bucket() -> str:
    bucket_name = os.environ.get("OSI_BUCKET_NAME", "")
    if not bucket_name:
        raise RuntimeError("OSI_BUCKET_NAME not configured")
    return bucket_name


MAX_IMPORT_PARSE_BYTES = 3 * 1024 * 1024
"""The largest upload an import reads, independently of its presigned upload URL.

Every import parses the file inside the metric API Lambda (512 MB, 30 s, about 0.3 of a vCPU) before it queues
anything. Measured on one core, an OSI file parses at about 2 s and 57 MB per MB (224 MB and 6.3 s at 3 MB, 342 MB and
10.6 s at 5 MB), so a larger file would run the Lambda out of time.
"""


class UnreadableUploadError(ValueError):
    """An upload every import answers 400: larger than the import reads, or not UTF-8 text."""


class UploadTooLargeError(UnreadableUploadError):
    """An upload larger than any file the import reads, refused from its size before it is read."""


def _read_from_s3(s3_key: str) -> str:
    """The uploaded file's text, read for every import that takes an ``s3Key``.

    Raises ``UploadTooLargeError`` for an upload over ``MAX_IMPORT_PARSE_BYTES`` (before reading it when S3 names its
    length, and after at most one byte past the cap otherwise) and ``UnreadableUploadError`` for one that is not UTF-8
    text, each answered 400 by the routes; an S3 failure raises as botocore raises it.
    """
    response = _get_s3_client().get_object(Bucket=_get_bucket(), Key=s3_key)
    content = read_import_text(response, MAX_IMPORT_PARSE_BYTES)
    logger.info("s3_content_read", size_chars=len(content))
    return content


def read_import_text(response: Mapping[str, Any], limit: int) -> str:
    """Read a UTF-8 import with a byte limit even when S3 omits the object's length."""
    if not isinstance(response, Mapping):
        raise UnreadableUploadError("S3 source response did not contain a readable Body")
    body = response.get("Body")
    if body is None or not callable(getattr(body, "read", None)):
        raise UnreadableUploadError("S3 source response did not contain a readable Body")
    with closing(body):
        size = response.get("ContentLength")
        if isinstance(size, int) and size > limit:
            raise UploadTooLargeError(f"the file is {size} bytes, larger than {limit} bytes, the most an import reads")
        data = body.read(limit + 1)
    if not isinstance(data, bytes):
        raise UnreadableUploadError("S3 source body must be bytes")
    if len(data) > limit:
        raise UploadTooLargeError(f"the file is larger than {limit} bytes, the most an import reads")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UnreadableUploadError(f"the uploaded file is not UTF-8 text (byte {exc.start})") from exc


def _uploaded(s3_key: str) -> str | dict[str, Any]:
    """The uploaded file's text, or the answer for one that is too large or not UTF-8 (400), missing (404) or unread."""
    try:
        return _read_from_s3(s3_key)
    except UnreadableUploadError as exc:
        return api_response(400, {"message": "OSI YAML parse errors", "errors": [f"$: {exc}"]})
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchKey", "404"):
            return api_response(404, {"message": "OSI YAML not found at the given s3Key"})
        logger.warning("s3_read_failed", error=type(exc).__name__)
        return api_response(503, {"message": "Failed to read from S3 — service unavailable, retry later"})
    except BotoCoreError as exc:  # S3 not reached: a timeout or an endpoint error, as the other imports answer it
        logger.warning("s3_read_failed", error=type(exc).__name__)
        return api_response(503, {"message": "Failed to read from S3 — service unavailable, retry later"})
    except Exception as exc:
        logger.warning("s3_read_failed", error=type(exc).__name__)
        return api_response(500, {"message": "Failed to read OSI YAML from S3"})


def _s3_unavailable(exc: Exception) -> bool:
    """Whether S3 was out of reach (a timeout, an endpoint error) or answered a 5xx, so a retry may succeed."""
    if isinstance(exc, BotoCoreError):
        return True
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) if isinstance(exc, ClientError) else 0
    return isinstance(status, int) and status >= 500


def _queued(
    content: str, namespace: str, metric_count: int, grant: Any, parse_result: Any, caller_context: dict[str, Any]
) -> dict[str, Any]:
    """Stage the file, create its job and enqueue its first chunk: 202 with the job, or the answer for what failed."""
    # Re-stage the exact bytes under a unique key even when the request used
    # S3. This binds every new job to a version returned by the bucket and
    # prevents a caller from changing the source between chunks or retries.
    try:
        staged_source = _write_to_s3(content, namespace)
    except Exception as exc:
        logger.exception("s3_write_for_async_failed", namespace=namespace)
        if _s3_unavailable(exc):
            return api_response(503, {"message": "Failed to stage content for async import — retry later"})
        return api_response(500, {"message": "Failed to stage content for async import"})
    s3_key = staged_source.key
    job, refused = _created_job(
        import_job_store.create_job,
        namespace,
        s3_key,
        metric_count,
        staged_source.version_id,
        grant,
        parse_result.warnings,
        caller_context,
    )
    if refused is not None:
        return refused
    try:
        _get_sqs().send_message(
            QueueUrl=_IMPORT_QUEUE_URL,
            MessageBody=json.dumps(
                {
                    "namespaceId": namespace,
                    "jobId": job["jobId"],
                    "s3Key": s3_key,
                    "offset": 0,
                    "chunkSize": 50,
                }
            ),
            MessageAttributes={
                "namespaceId": {"DataType": "String", "StringValue": namespace},
                "jobId": {"DataType": "String", "StringValue": job["jobId"]},
            },
        )
    except Exception:
        logger.exception("import_enqueue_failed", namespace=namespace, job_id=job["jobId"])
        import_job_store.complete_job(namespace, job["jobId"], status="FAILED")
        return api_response(500, {"message": "Failed to enqueue import job"})
    logger.info(
        "import_async_enqueued",
        namespace=namespace,
        job_id=job["jobId"],
        metric_count=metric_count,
    )
    return api_response(
        202,
        {
            "datasetsResolved": 0,
            "metricsCreated": 0,
            "metricsUpdated": 0,
            "jobId": job["jobId"],
            "status": "IN_PROGRESS",
        },
    )


def _created_job(
    create_job: Any,
    namespace: str,
    s3_key: str,
    metric_count: int,
    version_id: str | None,
    grant: Any,
    parse_warnings: list[Any],
    caller_context: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The new import job, with the file's parse warnings on it; or the 503 when the job store refuses to write it."""
    warnings = [f"{w.path}: {w.message}" for w in parse_warnings]
    job_warnings: dict[str, Any] = {"warnings": warnings} if warnings else {}
    try:
        job = create_job(
            namespace_id=namespace,
            s3_key=s3_key,
            metrics_total=metric_count,
            source_version_id=version_id,
            metric_grant=grant.to_record(),
            caller_context=caller_context,
            **job_warnings,
        )
    except Exception:
        logger.exception("import_job_create_failed", namespace=namespace)
        return {}, api_response(503, {"message": "Failed to create the import job — retry later"})
    return job, None


@dataclass(frozen=True)
class StagedImportSource:
    """A version-pinned source object for an asynchronous import job."""

    key: str
    version_id: str


def _write_to_s3(content: str, namespace: str) -> StagedImportSource:
    """Stage exact async input under a unique versioned key."""
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    s3_key = f"{namespace}/imports/jobs/{timestamp}-{uuid.uuid4()}.yaml"
    result = _get_s3_client().put_object(Bucket=_get_bucket(), Key=s3_key, Body=content.encode("utf-8"))
    version_id = result.get("VersionId") if isinstance(result, dict) else None
    if not is_immutable_version(version_id):
        raise RuntimeError("versioned S3 staging write did not return VersionId")
    logger.info("s3_inline_written", s3_key=s3_key, version_id=version_id, size_bytes=len(content))
    return StagedImportSource(key=s3_key, version_id=version_id)


# ── Handler ─────────────────────────────────────────────────────────────


def _require_write_targets(event: dict[str, Any], grant: metric_grant.MetricGrant) -> None:
    """Authorize each supplied metric before any name lookup or idempotent response replay."""
    if grant.allowed is None or not grant.strict:
        return
    body = metric_grant.request_body(event)
    content = body.get("content")
    if not content:
        key = body.get("s3Key")
        if is_callers_upload(key, grant.namespace, upload_owner(event)):
            content = _uploaded(key)
            if isinstance(content, dict):
                raise metric_grant.GrantRefusedError("import_document_unavailable", content)
    if not isinstance(content, str) or len(content.encode("utf-8")) > IMPORT_CONTENT_MAX_LENGTH:
        return  # malformed or oversized content is refused by the existing handler
    parsed = parse_osi_yaml(content)
    if parsed.document is not None:
        for metric in parsed.document.metrics or []:
            grant.require_write(metric.name)


@metric_grant.guarded("ImportOsi", admit=_require_write_targets)
@idempotent(operation="ImportOsi", replay_context=metric_grant.replay_context)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler for POST /namespaces/{ns}/import-osi.

    Retry-safe when the body carries a ``clientToken``: the token is validated,
    removed from the body, and used to replay the original response for a
    retried request (see ``coa_common.idempotency``).
    """
    namespace = event.get("pathParameters", {}).get("namespaceId", "")
    caller = get_caller_identity(event)
    logger.info("import_osi_start", namespace=namespace, caller=caller)

    try:
        grant = metric_grant.for_caller(event, namespace, "ImportOsi")
    except metric_grant.GrantRefusedError as refused:
        return refused.response

    # Parse request body
    try:
        body = json.loads(event.get("body") or "null")
    except (ValueError, TypeError, RecursionError):  # a decode error, too many digits, too deep
        return api_response(400, {"message": "Invalid JSON in request body"})

    if body is None or not isinstance(body, dict):
        return api_response(400, {"message": "Request body is required"})

    content = body.get("content", "")
    raw_s3_key: object = body.get("s3Key", "")
    has_s3_key = "s3Key" in body and raw_s3_key != ""
    # Contract bounds. Over-long inline content is answered 413 below (the byte
    # limit is stricter than the model's character limit); a non-string s3Key
    # fails the namespace-prefix check below.
    if content and not isinstance(content, str):
        return api_response(400, {"message": "content must be a string"})
    if isinstance(raw_s3_key, str) and len(raw_s3_key) > IMPORT_S3_KEY_MAX_LENGTH:
        return api_response(400, {"message": f"s3Key must be at most {IMPORT_S3_KEY_MAX_LENGTH} characters"})

    if content and has_s3_key:
        return api_response(400, {"message": "'content' and 's3Key' are mutually exclusive"})

    if has_s3_key:
        if not is_callers_upload(raw_s3_key, namespace, upload_owner(event)):
            return api_response(400, {"message": IMPORT_S3_KEY_SCOPE_ERROR})
        s3_key = raw_s3_key
        uploaded = _uploaded(s3_key)
        if isinstance(uploaded, dict):
            return uploaded
        content = uploaded
    elif content:
        s3_key = ""
        # The model bounds content at IMPORT_CONTENT_MAX_LENGTH characters; the
        # same number as a byte limit is never looser.
        if len(content.encode("utf-8")) > IMPORT_CONTENT_MAX_LENGTH:
            return api_response(
                413,
                {"message": "Inline content exceeds the 5 MiB limit. Reduce the file size before retrying."},
            )
    else:
        return api_response(400, {"message": "Either 'content' or 's3Key' is required"})

    parse_result = parse_osi_yaml(content)
    if not parse_result.success:
        error_messages = [f"{e.path}: {e.message}" for e in parse_result.errors]
        return api_response(400, {"message": "OSI YAML parse errors", "errors": error_messages})

    document = parse_result.document
    if document is None:
        return api_response(400, {"message": "Failed to parse OSI document"})
    try:
        for metric in document.metrics or []:
            grant.require_write(metric.name)
    except metric_grant.GrantRefusedError as refused:
        return refused.response

    # Async decision: if metric count exceeds threshold, process via SQS worker
    metric_count = len(document.metrics) if document.metrics else 0
    if metric_count > SYNC_THRESHOLD and _IMPORT_QUEUE_URL:
        return _queued(
            content,
            namespace,
            metric_count,
            grant,
            parse_result,
            (event.get("requestContext") or {}).get("authorizer") or {},
        )

    # Non-fatal parser findings (e.g. an ignored `x_coa:` block) ride along in the
    # response so an author sees why a metric landed without its COA metadata.
    warnings: list[str] = [f"{w.path}: {w.message}" for w in parse_result.warnings]

    # Fail closed when the lookup is unavailable. The lookup is only needed when a
    # datasets block is present.
    if document.datasets:
        try:
            lookup = _get_lookup(namespace)
        except SourceValidationUnavailableError as exc:
            logger.error("source_validation_unavailable", namespace=namespace, error=str(exc))
            return api_response(503, {"message": "Data source validation is unavailable — try again later"})
        resolution = resolve_datasets(document.datasets, lookup)
        if not resolution.success:
            error_messages = [f"Dataset '{e.dataset_name}': {e.reason}" for e in resolution.errors]
            return api_response(
                400,
                {"message": "Dataset resolution failed — all datasets must be onboarded", "errors": error_messages},
            )
        datasets_resolved = len(resolution.resolved)
    else:
        datasets_resolved = 0

    metrics_created = 0
    metrics_updated = 0
    neptune = _get_neptune()
    written: list[MetricDefinition] = []

    writer: MetricWriter | None = None  # read once per file, with the first metric
    ignored = ignored_expression_names(document.metrics)
    for osi_metric in document.metrics:
        try:
            metric_def = _osi_metric_to_definition(osi_metric, document, caller)
        except ValueError as exc:
            logger.info("osi_metric_skipped", metric=osi_metric.name, error=type(exc).__name__)
            warnings.append(f"Metric '{osi_metric.name}': skipped — {_bounded_reason(exc)}")
            continue
        warnings.extend(fragment_warnings(metric_def))

        if not (osi_metric.custom_extensions and osi_metric.custom_extensions.source_table):
            warnings.append(
                f"Metric '{osi_metric.name}': no source_table in custom_extensions — "
                f"defaulted to the metric name '{metric_def.source_table}'"
            )

        # Like create/update: the source must be approved (checked first) and the
        # declared sourceTable must exist. A rejected metric is skipped with a
        # warning; a validation outage fails the whole batch with 503.
        try:
            source_error = check_source_approved(namespace, metric_def.data_source_id)
            if source_error is None:
                source_error = check_source_table_exists(namespace, metric_def.data_source_id, metric_def.source_table)
        except SourceValidationUnavailableError as exc:
            logger.error("source_validation_unavailable", namespace=namespace, error=str(exc))
            _get_opensearch().embed_metrics(namespace, written, publication.deadline())  # the metrics already written
            return api_response(503, {"message": "Data source validation is unavailable — try again later"})
        if source_error:
            warnings.append(f"Metric '{metric_def.name}': skipped — {source_error}")
            continue

        # Resolve ontology concept names to full URIs
        if metric_def.ontology_concepts:
            try:
                metric_def.ontology_concepts = neptune.resolve_class_uris(namespace, metric_def.ontology_concepts)
            except Exception as exc:
                logger.warning("ontology_concept_resolution_failed", name=metric_def.name, error=str(exc))

        # Check if metric already exists: a raw SQL metric's subject, or a governed metric
        try:
            writer = _writer(namespace) if writer is None else writer
            held = writer.governed(metric_def.name) is not None
            existing = writer.definition(metric_def.name) if held else neptune.get_metric(namespace, metric_def.name)
        except Exception as exc:
            logger.warning("metric_lookup_failed", name=metric_def.name, error=str(exc), exc_info=True)
            warnings.append(_WARN_LOOKUP_FAILED.format(name=metric_def.name))
            continue

        skipped = _skip(metric_def.name, namespace, existing, grant, held)
        if skipped is not None:
            warnings.append(skipped)
            continue

        try:
            outcome, note = _write(writer, metric_def, existing, caller)
        except Exception as exc:
            logger.exception("metric_write_failed", name=osi_metric.name, error=str(exc))
            warnings.append(_WARN_WRITE_FAILED.format(name=osi_metric.name))
            continue
        warnings.extend([note] if note else [])
        if outcome == "skipped":
            continue
        metrics_created += outcome == "created"
        metrics_updated += outcome == "updated"
        warnings.extend(ignored_expression_warning(name) for name in ignored & {osi_metric.name})
        written.append(metric_def)

    unindexed = _get_opensearch().embed_metrics(namespace, written, publication.deadline())
    warnings.extend(_WARN_INDEXING_DELAYED.format(name=name) for name in unindexed)

    response_body: dict[str, Any] = {
        "datasetsResolved": datasets_resolved,
        "metricsCreated": metrics_created,
        "metricsUpdated": metrics_updated,
        "status": "COMPLETED",
    }
    if warnings:
        response_body["warnings"] = warnings

    logger.info(
        "import_osi_complete",
        namespace=namespace,
        datasets_resolved=datasets_resolved,
        metrics_created=metrics_created,
        metrics_updated=metrics_updated,
        warnings_count=len(warnings),
    )

    return api_response(200, response_body)


def _overwrite_warning(metric_name: str, existing: MetricDefinition, replacement: MetricDefinition) -> str:
    """Return the warning for an import that overwrites an existing metric (never quotes the label)."""
    author = (existing.defined_by or "").strip()
    author_detail = f" authored by {author}" if author else ""
    label_detail = label_cleared_detail(existing, replacement)
    return f"Metric '{metric_name}' overwritten (had existing metadata{author_detail}){label_detail}"


def label_cleared_detail(existing: MetricDefinition, replacement: MetricDefinition) -> str:
    """The warning suffix when an overwrite clears a label (empty otherwise). The label is never quoted."""
    if existing.label and not replacement.label:
        return "; its label was cleared because the import does not set one"
    return ""


_MAX_REASON = 200


def _bounded_reason(exc: ValueError) -> str:
    """Why a metric was not converted, cut to ``_MAX_REASON`` characters: a reason may quote most of the file."""
    reason = str(exc)
    return f"{reason[: _MAX_REASON - 1]}…" if len(reason) > _MAX_REASON else reason


def _osi_metric_to_definition(
    osi_metric: OsiMetric,
    document: Any,
    caller: str,
) -> MetricDefinition:
    """Convert an OSI metric to an internal MetricDefinition.

    Maps OSI dialects to internal dialects and extracts custom extension data.
    """
    fragment = _fragment_from_osi(osi_metric)
    dialects = (
        [] if fragment is not None else _osi_dialects(osi_metric)
    )  # the fragment wins; see ignored_expression_names
    _require_executable_body(dialects, fragment)

    data_source_id = ""
    source_table = ""
    unit = ""
    return_type = ""
    time_grain = ""
    ontology_concepts: list[str] = []
    label: str | None = None

    if osi_metric.custom_extensions:
        ext = osi_metric.custom_extensions
        if ext.label_error:
            raise ValueError(ext.label_error)
        label = None if ext.label is None else normalize_metric_label(ext.label)
        data_source_id = ext.data_source_id
        source_table = ext.source_table
        unit = ext.unit
        return_type = ext.return_type
        time_grain = ext.time_dimension
        ontology_concepts = ext.ontology_concepts

    # If no data_source_id from extensions, try to resolve from datasets
    if not data_source_id and document.datasets and len(document.datasets) == 1:
        data_source_id = document.datasets[0].data_source_id or document.datasets[0].name

    if not data_source_id:
        raise ValueError("No data_source_id in custom_extensions and cannot infer from datasets")

    if not source_table:
        # Default source_table to metric name if not specified. Logged because this
        # is the path an ignored vendor block (e.g. `x_coa:`) silently lands on.
        source_table = osi_metric.name
        logger.warning("osi_source_table_defaulted", metric=osi_metric.name, source_table=source_table)

    ai_context = None
    if osi_metric.ai_context:
        ai_context = MetricAiContext(
            synonyms=osi_metric.ai_context.synonyms,
            instructions=osi_metric.ai_context.instructions,
            examples=osi_metric.ai_context.examples,
        )

    default_time_grain = _map_time_dimension(time_grain) if time_grain else None

    definition = MetricDefinition(
        name=osi_metric.name,
        description=osi_metric.description,
        expression_dialects=dialects,
        data_source_id=data_source_id,
        source_table=source_table,
        default_time_grain=default_time_grain,
        unit=unit or None,
        return_type=return_type or None,
        ai_context=ai_context,
        ontology_concepts=ontology_concepts,
        defined_by=caller,
        effective_from=datetime.now(UTC).strftime("%Y-%m-%d"),
        fragment=fragment,
        label=label,
    )
    # The CreateMetric contract bounds: a metric stored outside them could not be
    # fetched, updated or deleted afterwards. Raised as ValueError so every import
    # path records it as that metric's error and carries on with the rest.
    bounds_error = check_metric_definition(definition)
    if bounds_error:
        raise ValueError(bounds_error)
    return definition


def _osi_dialects(osi_metric: OsiMetric) -> list[MetricDialect]:
    """Map the OSI metric's dialect expressions to internal dialects, enforcing the SQL contract."""
    dialects: list[MetricDialect] = []
    for expr in osi_metric.expression:
        if len(expr.expression) > MAX_SQL_EXPRESSION_LENGTH:
            raise ValueError(f"SQL expression must be at most {MAX_SQL_EXPRESSION_LENGTH} characters")
        try:
            internal_dialect = osi_dialect_to_internal(expr.dialect)
        except ValueError:
            # Unknown dialect — use as-is (lowercase)
            internal_dialect = expr.dialect.lower()
        # Import is another metric-persistence path, including the async worker
        # that reuses this converter. Enforce the same SQL contract as
        # CreateMetric/UpdateMetric so OSI cannot bypass onboarding.
        dml_error = check_data_modifying(expr.expression, internal_dialect)
        if dml_error:
            raise ValueError(dml_error)
        shape_error = check_select_shape(expr.expression, internal_dialect)
        if shape_error:
            raise ValueError(shape_error)
        dialects.append(MetricDialect(dialect=internal_dialect, expression=expr.expression))
    return dialects


def _require_executable_body(dialects: list[MetricDialect], fragment: FragmentSpec | None) -> None:
    """Require exactly one of expression or fragment, and a Tier 1-executable expression."""
    shape_error = body_shape_error(bool(dialects), fragment is not None)
    if shape_error is not None:
        raise ValueError(shape_error)

    if dialects:  # a fragment metric has no SQL statement for Tier 1 to execute
        tier1_error = check_tier1_execution_shape(
            [{"dialect": d.dialect, "expression": d.expression} for d in dialects]
        )
        if tier1_error:
            raise ValueError(tier1_error)


def _map_time_dimension(time_dim: str) -> str | None:
    """Map OSI time_dimension to internal TimeGrain enum value."""
    mapping = {
        "day": "DAY",
        "week": "WEEK",
        "month": "MONTH",
        "quarter": "QUARTER",
        "year": "YEAR",
    }
    return mapping.get(time_dim.lower())


def ignored_expression_names(metrics: Any) -> frozenset[str]:
    """The metrics whose expression is dropped because a fragment sits beside it: the fragment defines the metric."""
    return frozenset(
        m.name
        for m in metrics
        if isinstance(_osi_fragment(m), dict) and _osi_fragment(m) and isinstance(m.expression, list) and m.expression
    )


def _osi_fragment(osi_metric: Any) -> Any:
    """The fragment in the COA vendor extension."""
    return getattr(osi_metric.custom_extensions, "fragment", None)


def ignored_expression_warning(name: str) -> str:
    """The warning naming a metric's dropped expression, once the metric is written."""
    return f"Metric '{name}': the expression beside its fragment was ignored; the fragment defines the metric"


def _writer(namespace: str) -> MetricWriter:
    return main_writer.for_namespace(namespace)


def _skip(name: str, namespace: str, existing: Any, grant: Any, governed: bool) -> str | None:
    """Why the import leaves a metric unwritten: a stored one the grant hides, or a governed metric OSI 1.0 can't hold.

    ``governed`` is whether a governed metric holds the name; ``existing`` is None for one of a kind other than raw
    SQL or a fragment.
    """
    if (existing is not None or governed) and not grant.permits(name):
        return f"Metric '{name}': skipped — {metric_grant.overwrite_conflict(name, namespace)}"
    if governed and existing is None:
        return f"Metric '{name}': skipped — {governed_conflict(name, namespace)}"
    return None


def _write(writer: MetricWriter, metric_def: MetricDefinition, existing: Any, caller: str) -> tuple[str, str | None]:
    """Overwrite or create one metric: ``created``, ``updated`` or ``skipped`` (lost a race), and its warning."""
    try:
        outcome = writer.save(metric_def, caller)
    except ModelError as error:
        if error.code != "duplicate_name":
            raise
        return "skipped", f"Metric '{metric_def.name}': skipped — {created_meanwhile(metric_def.name)}"
    logger.info(f"metric_{outcome}_via_import", name=metric_def.name, namespace=writer.namespace)
    return outcome, None if existing is None else _overwrite_warning(metric_def.name, existing, metric_def)


def governed_conflict(name: str, namespace: str) -> str:
    """Why an OSI import does not write a governed metric OSI 1.0 can't hold (neither raw SQL nor a fragment)."""
    return f"a governed metric named '{name}' exists in namespace '{namespace}'; it was not imported"


def created_meanwhile(name: str) -> str:
    """Why an OSI import did not write a metric whose name another writer took since its checks."""
    return f"a metric named '{name}' was created meanwhile; it was not imported"


def fragment_warnings(definition: MetricDefinition) -> list[str]:
    """What the import says about the metric's fragment: each bound it ignores, then each point the API refuses."""
    unread = [
        f"Metric '{definition.name}': parameter {name!r} {place} {value!r} is not a plain ASCII number, so it sets "
        "nothing; it was imported as written"
        for name, place, value in (unread_numbers(definition.fragment) if definition.fragment is not None else [])
    ]
    return [*ignored_bound_warnings(definition), *unread, *contract_warnings(definition)]


def contract_warnings(definition: MetricDefinition) -> list[str]:
    """A warning for each point of the metric's fragment that CreateMetric's contract would refuse.

    Clients first: an earlier release's file may hold such a fragment, so it imports as written, named here. A bound
    that is not a number has its own warning (``ignored_bound_warnings``).
    """
    if definition.fragment is None:
        return []
    try:
        WireFragmentSpec.model_validate(fragment_to_dict(definition.fragment) or {})
    except ValidationError as exc:
        return [
            f"Metric '{definition.name}': fragment.{'.'.join(str(part) for part in error['loc'])} {error['msg']}; "
            "imported as written, though CreateMetric would refuse it"
            for error in exc.errors()
            if error["loc"][-1:] not in (("minimum",), ("maximum",))
        ]
    return []


def ignored_bound_warnings(definition: MetricDefinition) -> list[str]:
    """A warning for each NUMBER parameter bound of the metric that is not a number: imported, but it sets no bound."""
    if definition.fragment is None:
        return []
    return [
        f"Metric '{definition.name}': parameter '{param}' {bound} {value!r} is not a number; "
        "it was imported as written but sets no bound"
        for param, bound, value in ignored_bounds(definition.fragment)
    ]


def _fragment_from_osi(osi_metric: Any) -> FragmentSpec | None:
    """The fragment carried in the COA vendor extension, validated like a create request.

    The extension holds the storage form; it is checked through the same shared contract
    the API uses, so an OSI file can't import a fragment the API would have rejected. A
    ``default: null`` is the previous release's spelling of no default, and reads as omitted.
    """
    fragment = _osi_fragment(osi_metric)
    if not fragment:
        return None
    try:
        spec = FragmentSpec.from_dict(without_null_defaults(fragment))
    except ValueError as exc:
        raise ValueError(f"Invalid fragment in custom_extensions: {exc}") from exc
    errors = structural_errors(fragment_to_dict(spec) or {})
    if errors:
        raise ValueError("; ".join(errors))
    return spec
