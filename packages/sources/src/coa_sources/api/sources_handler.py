# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Sources API Lambda — unified source registry CRUD.

Single source of truth: all source data lives in sources-table.
  PK = NS#{namespaceId}, SK = SRC#{sourceId}

Routes:
  GET    /namespaces/{namespaceId}/sources                             — list
  POST   /namespaces/{namespaceId}/sources                             — create
  GET    /namespaces/{namespaceId}/sources/{sourceId}                  — get detail
  DELETE /namespaces/{namespaceId}/sources/{sourceId}                  — delete
  POST   /namespaces/{namespaceId}/sources/{sourceId}/rescan           — rescan
  POST   /namespaces/{namespaceId}/sources/{sourceId}/stop             — stop a document ingestion
  POST   /namespaces/{namespaceId}/sources/upload-urls                 — pre-signed S3 URLs
  GET    /namespaces/{namespaceId}/sources/{sourceId}/tables           — list tables (DataZone)
  GET    /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId} — get table (DataZone)
  POST   /namespaces/{namespaceId}/sources/{sourceId}/review           — review metadata (DataZone)
  GET    /namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}     — get scan job
  PUT    /namespaces/{namespaceId}/sources/{sourceId}/metadata         — update metadata
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import boto3
import structlog
from botocore.exceptions import BotoCoreError, ClientError
from coa_common import resolve_region
from coa_common.constants import (
    CANCELLATION_STATE_NONE,
    CANCELLATION_STATE_REQUESTED,
    PIPELINE_RUN_FIELDS,
    RUN_FENCE_CONDITION,
    RUN_FENCE_NAMES,
    SOURCE_ACTIVE_STATUSES,
    run_fence_values,
    stop_cleanup_execution_name,
    to_graphrag_tenant_id,
    validate_namespace_id,
    validate_source_id,
)
from coa_common.dao import DynamoDBDAO
from coa_common.dao.base import QueryParams
from coa_common.idempotency import idempotent_create
from coa_common.language_tags import LanguageTagError
from coa_common.logging import setup_logging
from coa_common.metrics import emit_metric
from coa_common.neptune_endpoints import (
    GRAPH_CLUSTER_CLAIM_ATTR,
    GRAPH_CLUSTER_CLAIM_SK,
    graph_cluster_claim_release,
    is_graph_cluster_claim_pk,
)
from coa_common.response import api_response, iso_to_epoch, modeled_error_headers
from coa_common.s3 import regional_s3_client
from coa_control_plane_server.models.create_source_input import CreateSourceInput
from coa_control_plane_server.models.extraction_config import ExtractionConfig
from coa_control_plane_server.models.get_source_output import GetSourceOutput
from coa_control_plane_server.models.scan_trigger import ScanTrigger
from coa_control_plane_server.models.source_status import SourceStatus
from coa_control_plane_server.models.source_sub_type import SourceSubType
from coa_control_plane_server.models.source_summary import SourceSummary
from coa_control_plane_server.models.source_type import SourceType
from pydantic import ValidationError

from coa_sources.client_errors import redact
from coa_sources.database.connectors.athena_catalog import (
    AthenaCatalogError,
    catalog_source_id,
    delete_lambda_catalog,
    derive_catalog_name,
)
from coa_sources.database.connectors.glue_connection_provisioner import (
    cleanup_federated_resources,
    revoke_consumer_select_native,
)
from coa_sources.database.databricks import (
    DatabricksConfigError,
    config_parameter_name,
    delete_config_parameter,
)
from coa_sources.database.glue_ownership import release_platform_catalog
from coa_sources.database.graph_verify import REACHABILITY_SCAN_TYPE, verify_message
from coa_sources.database.rescan_backup import BACKUP_SCAN_JOB_FIELD
from coa_sources.database.scan_run import CURRENT_SCAN_JOB_FIELD
from coa_sources.database.sub_types import (
    CONNECTOR_BACKED_SUB_TYPES,
    FEDERATED_TEARDOWN_SUB_TYPES,
    GRAPH_BACKED_SUB_TYPES,
    PLATFORM_CATALOG_CLAIM_SUB_TYPES,
)
from coa_sources.namespace_language import (
    NamespaceNotFoundError,
    namespace_language_from_item,
    resolve_namespace_language,
)
from coa_sources.utils import merge_extraction_config

from .contract import LIST_SOURCES_MAX_RESULTS, body_bound_error, label_bound_error, pagination_token_error
from .namespace_counters import adjust_namespace_source_count

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)


_SOURCES_TABLE: str = os.environ.get("SOURCES_TABLE", "")
_SOURCE_SCAN_JOBS_TABLE: str = os.environ.get("SOURCE_SCAN_JOBS_TABLE", "")
_SCAN_QUEUE_URL: str = os.environ.get("SCAN_QUEUE_URL", "")
# RDF_SPARQL (graph) sources skip the DB-scan pipeline: create and re-scan enqueue a
# reachability verify here instead (see coa_sources.database.graph_verify).
_GRAPH_VERIFY_QUEUE_URL: str = os.environ.get("GRAPH_VERIFY_QUEUE_URL", "")
_INGESTION_QUEUE_URL: str = os.environ.get("INGESTION_QUEUE_URL", "")
_REVIEW_QUEUE_URL: str = os.environ.get("REVIEW_QUEUE_URL", "")
_BUCKET_NAME: str = os.environ.get("BUCKET_NAME", "")
_DELETION_STATE_MACHINE_ARN: str = os.environ.get("DELETION_STATE_MACHINE_ARN", "")
# Run cleanup workflow a document stop starts.
_RUN_CLEANUP_STATE_MACHINE_ARN: str = os.environ.get("RUN_CLEANUP_STATE_MACHINE_ARN", "")
_METRIC_NAMESPACE = "COA/Sources"

# Queue feeding the database-source deletion worker. Empty means "not wired" and
# the delete finishes inline instead — see the fallback in ``_handle_delete``.
_SOURCE_DELETE_QUEUE_URL: str = os.environ.get("SOURCE_DELETE_QUEUE_URL", "")
_NAMESPACES_TABLE: str = os.environ.get("NAMESPACES_TABLE", "")
_AWS_REGION: str = resolve_region()
_SMUS_DOMAIN_ID: str = os.environ.get("SMUS_DOMAIN_ID", "")
_PROJECT_ACCESS_ROLE_ARN: str = os.environ.get("PROJECT_ACCESS_ROLE_ARN", "")
_FEDERATION_PROVISIONER_ROLE_ARN: str = os.environ.get("FEDERATION_PROVISIONER_ROLE_ARN", "")
# SSM parameter naming the serve-runtime role that a GLUE_DATABASE source's
# federation step grants Lake Formation SELECT to. Read here only to revoke that
# grant on delete; the parameter is read through the assumed federation
# provisioner session, which is the principal allowed to read it.
_CONSUMER_QUERY_ROLE_SSM_PARAM: str = os.environ.get("CONSUMER_QUERY_ROLE_SSM_PARAM", "")
# Upper clamp on the synchronous DataZone asset cleanup in the DELETE handler:
# the effective deadline is min(this budget, remaining Lambda time - safety
# margin). Work left over is finished by the namespace-deletion sweep. A
# misconfigured or absent value falls back to 240s.
try:
    _DATAZONE_CLEANUP_BUDGET_S: int = int(os.environ.get("DATAZONE_CLEANUP_BUDGET_S", "240"))
except (ValueError, TypeError):
    _DATAZONE_CLEANUP_BUDGET_S = 240
# Cooldown (seconds) for EVENT-triggered rescans: an upstream change burst can
# fire many Glue events in quick succession, so an EVENT rescan is skipped when
# the source was scanned within this window. Manual/scheduled rescans ignore it.
# Guarded like the budget above: a bad value must not crash cold start.
try:
    _EVENT_RESCAN_COOLDOWN_S: int = int(os.environ.get("EVENT_RESCAN_COOLDOWN_S", "300"))
except (ValueError, TypeError):
    _EVENT_RESCAN_COOLDOWN_S = 300

_DEFAULT_MAX_RESULTS = 100
_MAX_RESULTS_LIMIT = LIST_SOURCES_MAX_RESULTS
_MAX_UPLOAD_FILES = 100
_MAX_REVIEW_TABLES = 500
_UPLOAD_URL_EXPIRY_SECONDS = 900

_BY_NAMESPACE_GSI = "ByNamespace"
_BY_SOURCE_TYPE_GSI = "BySourceType"

# Which DatabaseSourceDetail member carries a sub-type's configuration. The
# sources table stores the config in one untyped column, and GlueConfiguration
# requires catalogId and region, so reading a non-Glue row as Glue fails
# GetSourceOutput validation and turns GET into a 500. Keep one entry per
# DATABASE sub-type.
_DETAIL_CONFIG_KEYS: dict[str, str] = {
    SourceSubType.GLUE_DATABASE.value: "glueConfiguration",
    SourceSubType.JDBC_DATABASE.value: "jdbcConfiguration",
    SourceSubType.CUSTOM_CONNECTOR.value: "customConnectorConfiguration",
    SourceSubType.DATABRICKS_SQL_WAREHOUSE.value: "databricksSqlWarehouseConfiguration",
    SourceSubType.RDF_SPARQL.value: "sparqlConfiguration",
}

# How a row this map does not cover is read: as Glue. The fallback is logged
# because the resulting pydantic error names catalogId, not the missing mapping.
_FALLBACK_CONFIG_KEY = "glueConfiguration"


_dao: DynamoDBDAO | None = None
_scan_dao: DynamoDBDAO | None = None
_ns_dao: DynamoDBDAO | None = None
_sqs = None
_s3 = None
_sfn = None
_sts = None


def _get_dao() -> DynamoDBDAO:
    global _dao
    if _dao is None:
        if not _SOURCES_TABLE:
            raise RuntimeError("SOURCES_TABLE env var not set")
        _dao = DynamoDBDAO(_SOURCES_TABLE, region=_AWS_REGION)
    return _dao


def _get_scan_dao() -> DynamoDBDAO:
    global _scan_dao
    if _scan_dao is None:
        if not _SOURCE_SCAN_JOBS_TABLE:
            raise RuntimeError("SOURCE_SCAN_JOBS_TABLE env var not set")
        _scan_dao = DynamoDBDAO(_SOURCE_SCAN_JOBS_TABLE, region=_AWS_REGION)
    return _scan_dao


def _get_ns_dao() -> DynamoDBDAO:
    global _ns_dao
    if _ns_dao is None:
        if not _NAMESPACES_TABLE:
            raise RuntimeError("NAMESPACES_TABLE env var not set")
        _ns_dao = DynamoDBDAO(_NAMESPACES_TABLE, region=_AWS_REGION)
    return _ns_dao


def _get_sqs():
    global _sqs
    if _sqs is None:
        _sqs = boto3.client("sqs", region_name=_AWS_REGION)
    return _sqs


def _get_s3():
    global _s3
    if _s3 is None:
        # Pin SigV4 for presigned document-upload URLs: a no-Config client
        # falls back to the deprecated SigV2 presigner in pre-2014 regions,
        # and SigV2-only regions can't presign at all. Only ContentType is
        # signed (see document_routes._handle_upload_urls), so browser PUTs
        # stay valid under SigV4. Regional hostname: see regional_s3_client.
        _s3 = regional_s3_client(_AWS_REGION)
    return _s3


def _get_sfn():
    global _sfn
    if _sfn is None:
        _sfn = boto3.client("stepfunctions", region_name=_AWS_REGION)
    return _sfn


def _get_sts():
    global _sts
    if _sts is None:
        _sts = boto3.client("sts", region_name=_AWS_REGION)
    return _sts


def _cleanup_deadline(context: Any, margin_s: float = 2.0) -> float:
    """Derive a monotonic deadline from the Lambda runtime's remaining time.

    The effective deadline is the minimum of the time remaining on the Lambda
    (less ``margin_s``) and ``_DATAZONE_CLEANUP_BUDGET_S``, so the env budget can
    shrink the window but never extend it past the real Lambda timeout.

    When *context* is ``None`` or lacks ``get_remaining_time_in_millis``
    (unit tests, non-Lambda runtimes) the env budget is used as-is.
    """
    now = time.monotonic()
    env_deadline = now + _DATAZONE_CLEANUP_BUDGET_S

    remaining_ms: int | None = None
    if context is not None:
        getter = getattr(context, "get_remaining_time_in_millis", None)
        if callable(getter):
            try:
                remaining_ms = int(getter())
            except Exception:
                logger.warning("cleanup_deadline_remaining_time_failed", exc_info=True)

    if remaining_ms is not None:
        derived_deadline = now + (remaining_ms / 1000.0) - margin_s
        return min(derived_deadline, env_deadline)

    return env_deadline


def _is_condition_failure(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _within_event_cooldown(item: dict[str, Any]) -> bool:
    """True when the source was scanned within the EVENT-rescan cooldown window.

    Used to coalesce bursts of upstream change events into a single rescan.
    """
    last = item.get("lastScanAt")
    if not last:
        return False
    try:
        last_dt = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
    except ValueError:
        return False
    return (datetime.now(UTC) - last_dt).total_seconds() < _EVENT_RESCAN_COOLDOWN_S


# Source-row attribute the re-scan trigger writes when it takes the scan lock:
# the status the source was in before the scan it is starting, carried unchanged
# through retries from SCAN_FAILED. See ``_rescan_origin``.
_PRE_SCAN_STATUS_FIELD = "preScanStatus"


def _rescan_origin(item: dict[str, Any]) -> str:
    """Status a database source was in before the scans now being retried began.

    For any status but SCAN_FAILED that is the current status. A SCAN_FAILED
    source answers with the origin the failed run recorded, because a failed
    re-scan of an approved source leaves its curated assets live and must not be
    retried as a first scan. A row that failed before the origin was recorded
    falls back to ``tablesApproved``: above zero means an approved source's
    re-scan failed, so it is treated as APPROVED.
    """
    status = str(item.get("status", ""))
    if status != SourceStatus.SCAN_FAILED:
        return status
    recorded = item.get(_PRE_SCAN_STATUS_FIELD)
    if recorded:
        return str(recorded)
    try:
        tables_approved = int(item.get("tablesApproved") or 0)
    except (TypeError, ValueError):
        tables_approved = 0
    return SourceStatus.APPROVED if tables_approved > 0 else SourceStatus.SCAN_FAILED


def _source_id_from_item(item: dict[str, Any]) -> str:
    sk = item.get("SK", "")
    return sk.removeprefix("SRC#") if sk.startswith("SRC#") else sk


def _item_to_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Project a sources-table item to the SourceSummary response shape."""
    data = {
        "sourceId": _source_id_from_item(item),
        "namespaceId": item.get("namespaceId"),
        "name": item.get("name"),
        "sourceType": item.get("sourceType"),
        "sourceSubType": item.get("sourceSubType"),
        "status": item.get("status"),
        "createdAt": iso_to_epoch(item.get("createdAt", "")),
    }
    if "updatedAt" in item:
        data["updatedAt"] = iso_to_epoch(item["updatedAt"])
    if "tablesDiscovered" in item and item["tablesDiscovered"] is not None:
        data["tablesDiscovered"] = int(item["tablesDiscovered"])
    summary = SourceSummary.from_dict(data)
    assert summary is not None
    return summary.to_dict()


def _build_database_detail(item: dict[str, Any]) -> dict[str, Any] | None:
    """Build a DatabaseSourceDetail dict from a sources-table item.

    The stored `configuration` blob is surfaced under the member the row's
    sourceSubType selects (see _DETAIL_CONFIG_KEYS).
    """
    db: dict[str, Any] = {}
    if item.get("configuration"):
        with contextlib.suppress(json.JSONDecodeError, ValueError):
            parsed = json.loads(item["configuration"])
            # Type the blob from the sub-type. SourceSubType mixes in str, so it
            # hashes and compares as its value — the lookup accepts a raw DDB
            # string or a SourceSubType alike.
            sub_type: Any = item.get("sourceSubType") or ""
            config_key = _DETAIL_CONFIG_KEYS.get(sub_type)
            if config_key is None:
                logger.warning("source_sub_type_unmapped", sub_type=sub_type or None, read_as=_FALLBACK_CONFIG_KEY)
                config_key = _FALLBACK_CONFIG_KEY
            db[config_key] = parsed
    for field in _DETAIL_CONFIG_KEYS.values():
        if field in item and item[field] is not None:
            val = item[field]
            db[field] = json.loads(val) if isinstance(val, str) else val
    for field in (
        "tablesDiscovered",
        "tablesApproved",
        "lastScanJobId",
        "metadataEnrichmentEnabled",
        # Execution engine (ATHENA default, or REDSHIFT for Glue-via-Redshift).
        # Read-only, system-set at creation from the resolved queryEngine.
        "queryEngine",
        # Athena federation references — read-only, system-managed.
        # Populated only for JDBC sub-types after a successful first scan.
        "glueConnectionName",
        "athenaDataCatalogName",
    ):
        if field in item and item[field] is not None:
            db[field] = item[field]
    # redshiftWorkgroup is persisted as a top-level column (only when the Glue source
    # executes via Redshift). Surface it inside glueConfiguration so the source-detail
    # API + UI can show the chosen engine's workgroup.
    if item.get("redshiftWorkgroup") and isinstance(db.get("glueConfiguration"), dict):
        db["glueConfiguration"]["redshiftWorkgroup"] = item["redshiftWorkgroup"]
        db["glueConfiguration"].setdefault("executionEngine", "REDSHIFT")
    if item.get("lastScanAt"):
        db["lastScanAt"] = iso_to_epoch(item["lastScanAt"])
    if item.get("rescanSchedule"):
        db["rescanSchedule"] = item["rescanSchedule"]
    if item.get("eventRescan"):
        db["eventRescan"] = item["eventRescan"]
    return db or None


def _build_document_detail(item: dict[str, Any], metrics: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Build a DocumentSourceDetail dict from a sources-table item.

    ``metrics`` is the optional per-source KG-build metrics record
    (PK=METRICS#{ns}, SK=KGBUILD#{ds}), written by the graphrag ProgressMonitor
    as plain Number counters (atomic ADD, main-process/single-threaded — so the
    counts are exact without cross-process distinct sets). Stage progress:
      - ``documentsProcessed`` — docs that completed LLM extraction
      - ``chunksLLM``   — chunks that completed LLM extraction
      - ``chunksEmbed`` — chunk nodes written to the OSS vector store
      - ``chunksGraph`` — chunk nodes written to the Neptune graph store
    """
    doc: dict[str, Any] = {}
    for field in (
        "s3Prefixes",
        "sourceBucketArn",
        "roleArn",
        "extractionConfig",
        "currentRunId",
        "filesTotal",
        "filesSkipped",
        "filesErrored",
    ):
        if field in item and item[field] is not None:
            doc[field] = item[field]

    # DynamoDB returns Numbers as Decimal; the run identity a client echoes back
    # to address one run must serialize as the Smithy Long, not "3.0".
    generation = item.get("ingestionGeneration")
    if generation is not None:
        doc["ingestionGeneration"] = int(generation)

    # extractionConfig is stored in DDB, which marshals Integer fields as Number;
    # boto3 reads them back as Decimal -> they serialize to "0.0" in JSON, breaking
    # the Smithy Integer contract for the chunkSize/chunkOverlap fields.
    # Coerce them back to int on readback so the API honours its own model
    # (0 == "use the graphrag-toolkit default", not 0.0).
    ec = doc.get("extractionConfig")
    if isinstance(ec, dict):
        for int_field in ("chunkSize", "chunkOverlap"):
            v = ec.get(int_field)
            if v is not None:
                try:
                    ec[int_field] = int(v)
                except (TypeError, ValueError) as exc:
                    # Leave the raw value in place rather than dropping the field;
                    # log loudly so a contract-violating DDB value is diagnosable
                    # instead of silently emitting a non-integer to the client.
                    logger.warning(
                        "failed to coerce extractionConfig int field on readback",
                        field=int_field,
                        value=v,
                        error=str(exc),
                    )

    if metrics:
        # Stage metrics are plain Number counters written by the ProgressMonitor.
        def _num(field: str) -> int | None:
            v = metrics.get(field)
            return int(v) if v is not None and not isinstance(v, (set, frozenset)) else None

        for src_field, api_field in (
            ("documents_processed", "documentsProcessed"),
            ("chunks_llm", "chunksLLM"),
            ("chunks_embed", "chunksEmbed"),
            ("chunks_graph", "chunksGraph"),
        ):
            n = _num(src_field)
            if n is not None:
                doc[api_field] = n

    # Parse errorMessage — may be:
    #   1. A plain string (e.g. from sources_handler itself)
    #   2. A Lambda error envelope: {"errorMessage": "...", "errorType": "..."}
    #   3. A raw ECS task JSON blob with "StoppedReason" and "Containers[].Reason"
    # The Step Functions failure path stores the failing Lambda's raw error
    # cause here, so redact what is returned: no ARNs, account ids, endpoints or
    # tracebacks reach the caller (rows written before this change included).
    raw_error = item.get("errorMessage")
    if raw_error:
        doc["errorMessage"] = redact(_parse_error_message(raw_error))

    if item.get("preprocessingIssues"):
        val = item["preprocessingIssues"]
        if isinstance(val, str):
            with contextlib.suppress(json.JSONDecodeError, ValueError):
                doc["preprocessingIssues"] = _redacted_issues(json.loads(val))
        else:
            doc["preprocessingIssues"] = _redacted_issues(val)
    return doc or None


def _redacted_issues(issues: Any) -> Any:
    """Stored preprocessing issues with every reason redacted.

    Rows written before reasons were redacted at write time hold the raw exception text, which can name
    a service bucket or endpoint.
    """
    if not isinstance(issues, list):
        return issues
    return [
        {**issue, "reason": redact(issue["reason"])}
        if isinstance(issue, dict) and isinstance(issue.get("reason"), str)
        else issue
        for issue in issues
    ]


def _parse_error_message(raw: Any) -> str:
    """Extract a human-readable error message from various error formats.

    Handles:
    - Plain strings — returned as-is
    - Lambda error envelopes: {"errorMessage": "...", "errorType": "..."}
    - ECS task JSON blobs: {"StoppedReason": "...", "Containers": [...]}
    """
    if not isinstance(raw, str):
        return str(raw)
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return raw  # plain string

    if not isinstance(parsed, dict):
        return raw

    # Lambda error envelope
    if "errorMessage" in parsed:
        return str(parsed["errorMessage"])

    # ECS task JSON — extract StoppedReason + first container exit reason
    if "StoppedReason" in parsed or "Containers" in parsed:
        parts: list[str] = []
        stopped_reason = parsed.get("StoppedReason", "")
        if stopped_reason:
            parts.append(stopped_reason)
        containers = parsed.get("Containers", [])
        if containers and isinstance(containers, list):
            first = containers[0]
            if isinstance(first, dict):
                exit_code = first.get("ExitCode")
                reason = first.get("Reason", "")
                name = first.get("Name", "container")
                if reason:
                    parts.append(f"{name}: {reason}")
                elif exit_code is not None and exit_code != 0:
                    parts.append(f"{name} exited with code {exit_code}")
        return " — ".join(parts) if parts else "ECS task failed"

    return raw


def _item_to_detail(item: dict[str, Any], metrics: dict[str, Any] | None = None) -> dict[str, Any]:
    """Project a sources-table item to the GetSourceOutput response shape.

    Uses the generated GetSourceOutput Pydantic model for serialization,
    ``metrics`` is the optional
    per-source KG-build metrics record used to enrich document-source details.
    """
    source_type = item.get("sourceType", "")
    data: dict[str, Any] = {
        "sourceId": _source_id_from_item(item),
        "namespaceId": item.get("namespaceId"),
        "name": item.get("name"),
        "sourceType": source_type,
        "sourceSubType": item.get("sourceSubType"),
        "status": item.get("status"),
        "createdAt": iso_to_epoch(item.get("createdAt", "")),
    }
    if "updatedAt" in item:
        data["updatedAt"] = iso_to_epoch(item["updatedAt"])

    if source_type == SourceType.DATABASE:
        db_detail = _build_database_detail(item)
        if db_detail:
            data["databaseDetails"] = db_detail
    else:
        doc_detail = _build_document_detail(item, metrics)
        if doc_detail:
            data["documentDetails"] = doc_detail

    detail = GetSourceOutput.from_dict(data)
    assert detail is not None
    return detail.to_dict()


from .database_routes import (  # noqa: E402
    _DYING_STATUSES,
    _create_database_source,
    _delete_rescan_schedule,
    _disable_event_rule,
    _handle_approve_source,
    _handle_get_scan_job,
    _handle_get_table,
    _handle_keep_rescan_removal,
    _handle_list_scan_jobs,
    _handle_list_tables,
    _handle_put_event_rescan,
    _handle_put_rescan_schedule,
    _handle_reject_source,
    _handle_review_column,
    _handle_review_table,
    _handle_update_column_metadata,
    _handle_update_metadata,
    _handle_update_table_keys,
    _handle_update_table_metadata,
    _remember_secret_binding,
)
from .document_routes import _create_document_source, _handle_upload_urls  # noqa: E402


def _handle_list(event: dict[str, Any], namespace_id: str) -> dict[str, Any]:
    qs = event.get("queryStringParameters") or {}
    source_type: str | None = qs.get("sourceType") or None
    if source_type and source_type not in {t.value for t in SourceType}:
        valid = ", ".join(sorted(t.value for t in SourceType))
        return api_response(400, {"error": f"sourceType must be one of: {valid}"})

    try:
        max_results = int(qs.get("maxResults", str(_DEFAULT_MAX_RESULTS)))
        if not (1 <= max_results <= _MAX_RESULTS_LIMIT):
            return api_response(400, {"error": f"maxResults must be between 1 and {_MAX_RESULTS_LIMIT}"})
    except (ValueError, TypeError):
        return api_response(400, {"error": "maxResults must be a valid integer"})

    next_token: str | None = qs.get("nextToken")
    token_error = pagination_token_error(next_token)
    if token_error:
        return api_response(400, {"error": token_error})
    exclusive_start_key: dict[str, Any] | None = None
    if next_token:
        try:
            exclusive_start_key = json.loads(base64.b64decode(next_token).decode())
        except Exception:
            return api_response(400, {"error": "Invalid nextToken"})
        # A token minted for another namespace (or hand-edited) would otherwise
        # reach DynamoDB as an out-of-partition start key and fail as a 500.
        if not isinstance(exclusive_start_key, dict) or exclusive_start_key.get("namespaceId") != namespace_id:
            return api_response(400, {"error": "Invalid nextToken"})

    try:
        if source_type:
            result = _get_dao().query(
                QueryParams(
                    key_condition="#pk = :ns AND begins_with(#sk, :prefix)",
                    expression_values={":ns": namespace_id, ":prefix": f"{source_type}#"},
                    expression_names={"#pk": "namespaceId", "#sk": "sourceTypeCreatedAt"},
                    index_name=_BY_SOURCE_TYPE_GSI,
                    limit=max_results,
                    exclusive_start_key=exclusive_start_key,
                    scan_forward=False,
                )
            )
        else:
            result = _get_dao().query(
                QueryParams(
                    key_condition="#pk = :ns",
                    expression_values={":ns": namespace_id},
                    expression_names={"#pk": "namespaceId"},
                    index_name=_BY_NAMESPACE_GSI,
                    limit=max_results,
                    exclusive_start_key=exclusive_start_key,
                    scan_forward=False,
                )
            )
    except ClientError as exc:
        if exclusive_start_key and exc.response.get("Error", {}).get("Code") == "ValidationException":
            return api_response(400, {"error": "Invalid nextToken"})
        logger.exception("ddb_query_failed", namespace_id=namespace_id)
        return api_response(500, {"error": "Internal server error"})

    body: dict[str, Any] = {"items": [_item_to_summary(i) for i in result.items]}
    if result.last_evaluated_key:
        body["nextToken"] = base64.b64encode(json.dumps(result.last_evaluated_key, default=str).encode()).decode()
    return api_response(200, body)


def _validation_message(exc: ValidationError) -> str:
    """The first validation error, prefixed with the field it is about.

    Pydantic's own message for a pattern failure is the bare regular expression, which
    does not say which of a request's fields it rejected.
    """
    errors = exc.errors()
    if not errors:
        return str(exc)
    first = errors[0]
    field = ".".join(str(part) for part in first.get("loc", ()))
    return f"Invalid {field}: {first['msg']}" if field else first["msg"]


def _handle_create(event: dict[str, Any], namespace_id: str) -> dict[str, Any]:
    try:
        raw: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})

    # Parse and validate via generated Smithy model
    try:
        req = CreateSourceInput.model_validate(raw)
    except ValidationError as exc:
        return api_response(400, {"error": _validation_message(exc)})

    # Verify namespace exists and resolve its language. The language is the
    # namespace's, never the request's: the snapshot taken here travels in the
    # scan/ingestion job input so the workers need not (and must not) re-read it.
    ns_item = _get_ns_dao().get({"PK": f"NS#{namespace_id}", "SK": "METADATA"})
    if not ns_item:
        return api_response(404, {"error": f"Namespace not found: {namespace_id}"})
    namespace_language = namespace_language_from_item(ns_item, namespace_id)

    if req.source_type == SourceType.DATABASE:
        if not req.database_source:
            return api_response(400, {"error": "databaseSource is required when sourceType=DATABASE"})
        return _create_database_source(req.database_source, namespace_id, namespace_language=namespace_language)
    else:
        if not req.document_source:
            return api_response(400, {"error": "documentSource is required when sourceType=DOCUMENTS"})
        return _create_document_source(req.document_source, namespace_id, event, namespace_language=namespace_language)


def _handle_get(namespace_id: str, source_id: str) -> dict[str, Any]:
    try:
        item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("ddb_get_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    if not item:
        return api_response(404, {"error": f"Source '{source_id}' not found"})

    # Best-effort: enrich document sources with KG-build metrics. Stored in a
    # dedicated partition (PK=METRICS#{ns}, SK=KGBUILD#{ds}) on the same table.
    # A missing/failed read must never break the detail view.
    metrics: dict[str, Any] | None = None
    if item.get("sourceType") != SourceType.DATABASE:
        try:
            metrics = _get_dao().get({"PK": f"METRICS#{namespace_id}", "SK": f"KGBUILD#{source_id}"})
        except (BotoCoreError, ClientError):
            logger.warning("kg_metrics_get_failed", source_id=source_id, exc_info=True)

    return api_response(200, _item_to_detail(item, metrics))


def _delete_source_datazone_assets(
    namespace_id: str,
    source_id: str,
    context: Any = None,
) -> tuple[int, bool]:
    """Remove all DataZone (SageMaker Unified Studio Catalog) assets for a source.

    Assets are named ``DS#{sourceId}:{tableId}`` in the namespace's DataZone
    project. Two-phase: first fully paginate ``search_assets`` and collect every
    matching asset id, THEN delete from the materialized list. DataZone search
    pages over a live result set, so deleting mid-pagination makes the next-page
    token skip unseen matches. A single derived deadline bounds both phases.

    Returns ``(removed, complete)``: the number of assets deleted, and whether
    cleanup ran to completion. ``complete`` is ``False`` when the search or the
    delete loop stopped early on the deadline, the pagination cap was hit, or any
    ``delete_asset`` failed; the caller (``finish_database_source_deletion``)
    must then NOT delete the source row, so the delete can be retried. Raises if
    the SMUS client cannot be built or the domain/project is missing.
    """
    # Imported lazily to avoid module-load-time SMUS client construction
    # (the SMUS client touches AWS config and slows cold starts otherwise).
    from .database_routes import _get_smus_client, _resolve_project_id

    if not _SMUS_DOMAIN_ID:
        logger.info("datazone_asset_cleanup_skipped_no_domain", source_id=source_id)
        # No domain configured: nothing to clean, so nothing is left behind.
        return 0, True

    project_id = _resolve_project_id(namespace_id)
    if not project_id:
        logger.warning(
            "datazone_asset_cleanup_skipped_no_project",
            namespace_id=namespace_id,
            source_id=source_id,
        )
        # Domain IS configured but the project could not be resolved — assets may
        # exist and we cannot reach them. Report incomplete so the row survives
        # and the delete is retried rather than orphaning them.
        return 0, False

    client = _get_smus_client()
    ds_key = f"DS#{source_id}"
    max_pages = 100

    deadline = _cleanup_deadline(context)

    # Phase 1: collect matching asset ids without deleting (see docstring). The
    # deadline is checked between pages so a near-timeout Lambda exits cleanly.
    asset_ids: list[str] = []
    search_stopped_early = False
    next_token: str | None = None
    for _ in range(max_pages):
        if time.monotonic() > deadline:
            search_stopped_early = True
            logger.warning(
                "datazone_asset_search_deadline_exceeded",
                source_id=source_id,
                collected=len(asset_ids),
            )
            break
        result = client.search_assets(
            project_id=project_id,
            search_text=ds_key,
            max_results=50,
            next_token=next_token,
        )
        for asset in result.items:
            # Search is fuzzy; only keep assets whose name actually
            # belongs to this source (matching the "DS#<id>:<table>" prefix).
            if asset.name.startswith(f"{ds_key}:"):
                asset_ids.append(asset.asset_id)
        next_token = result.next_token
        if not next_token:
            break
    else:
        # Loop ran the full max_pages without exhausting the cursor: there are
        # more assets than we enumerated, so cleanup cannot be complete.
        search_stopped_early = True
        logger.warning("datazone_asset_cleanup_pagination_limit", source_id=source_id, max_pages=max_pages)

    # Visibility into the collection phase — a low count here vs. expected
    # table count is the first signal when chasing orphaned assets.
    logger.info(
        "datazone_asset_cleanup_collected",
        source_id=source_id,
        asset_count=len(asset_ids),
        search_stopped_early=search_stopped_early,
    )

    # Phase 2: delete from the materialized list, bounded by the same deadline;
    # the namespace-deletion sweep finishes the rest.
    removed = 0
    delete_stopped_early = False
    delete_failures = 0
    for idx, asset_id in enumerate(asset_ids):
        if time.monotonic() > deadline:
            delete_stopped_early = True
            logger.warning(
                "datazone_asset_cleanup_budget_exceeded",
                source_id=source_id,
                deleted=removed,
                remaining=len(asset_ids) - idx,
                budget_s=_DATAZONE_CLEANUP_BUDGET_S,
            )
            break
        try:
            client.delete_asset(asset_id=asset_id)
            removed += 1
        except ClientError as exc:
            # Surface the DataZone error code to aid triage (throttling,
            # access-denied, already-deleted). Best-effort: keep deleting, but
            # count the miss so the caller knows the asset may still be there.
            delete_failures += 1
            logger.exception(
                "datazone_asset_delete_failed",
                asset_id=asset_id,
                source_id=source_id,
                error_code=exc.response.get("Error", {}).get("Code"),
            )
        except BotoCoreError:
            # Connection/timeout/credential-resolution failures from the SDK
            # layer (no response payload). Still best-effort: keep deleting.
            delete_failures += 1
            logger.exception(
                "datazone_asset_delete_failed",
                asset_id=asset_id,
                source_id=source_id,
            )
        except Exception:
            # Last-resort catch so one unexpected per-asset error can't strand
            # the rest of the cleanup. This loop is best-effort by design (the
            # caller in _handle_delete already treats the whole call as such);
            # narrowing further would abort cleanup of every remaining asset.
            delete_failures += 1
            logger.exception(
                "datazone_asset_delete_unexpected_error",
                asset_id=asset_id,
                source_id=source_id,
            )

    # Complete only if we enumerated every page, deleted every collected asset
    # within the deadline, and no individual delete failed. Any of those means
    # an asset may still exist, so the caller must keep the row and retry.
    complete = not search_stopped_early and not delete_stopped_early and delete_failures == 0
    return removed, complete


def _delete_source_scan_jobs(source_id: str) -> int:
    """Delete all scan-job rows for a source.

    Scan jobs live in ``source-scan-jobs`` with ``PK=SRC#{sourceId}`` and
    ``SK=<ISO timestamp>``. Pages through the primary index, batches the
    deletes, and returns the total removed.
    """
    dao = _get_scan_dao()
    keys: list[dict[str, str]] = []
    last_evaluated_key: dict[str, Any] | None = None
    max_pages = 100

    for _ in range(max_pages):
        result = dao.query(
            QueryParams(
                key_condition="PK = :pk",
                expression_values={":pk": f"SRC#{source_id}"},
                exclusive_start_key=last_evaluated_key,
            )
        )
        keys.extend({"PK": item["PK"], "SK": item["SK"]} for item in result.items)
        if not result.last_evaluated_key:
            break
        last_evaluated_key = result.last_evaluated_key
    else:
        logger.warning("scan_job_cleanup_pagination_limit", source_id=source_id, max_pages=max_pages)

    if keys:
        dao.batch_delete(keys)
    return len(keys)


# Statuses in which a prior delete attempt has ALREADY counted the source out of
# the namespace total. The count is decremented once, when the source first
# leaves the active set for DELETING; a DELETE retried after DELETE_FAILED (or a
# race that already flipped it to DELETING) re-enters _handle_delete and must not
# decrement again, or the namespace sourceCount drifts one low per retry.
_ALREADY_DECREMENTED_STATUSES = frozenset({SourceStatus.DELETING, SourceStatus.DELETE_FAILED})

# Guard for the flip to DELETING. A status check alone passes on a missing item, so
# a row deleted by a concurrent worker would be upserted back as a key-only ghost.
# Explicit names/values rather than an Attr: boto3 renders Attr placeholders as
# :v0.., which silently overwrite the DAO's own SET placeholders of the same name.
_TO_DELETING_GUARD: dict[str, Any] = {
    "condition": "attribute_exists(PK) AND #st <> :deleting",
    "condition_names": {"#st": "status"},
    "condition_values": {":deleting": SourceStatus.DELETING},
}

# A document source's flip to DELETING also refuses every active status in the
# same write, not only in the read before it: a stop can move STOP_FAILED back
# to STOPPING between the two, and two graph deletions of one source must not run
# at once. DELETING is among them, as the shared guard requires.
_DOC_ACTIVE_VALUES: dict[str, str] = {f":active_{i}": status for i, status in enumerate(sorted(SOURCE_ACTIVE_STATUSES))}
_DOC_TO_DELETING_GUARD: dict[str, Any] = {
    "condition": f"attribute_exists(PK) AND NOT (#st IN ({', '.join(_DOC_ACTIVE_VALUES)}))",
    "condition_names": {"#st": "status"},
    "condition_values": _DOC_ACTIVE_VALUES,
}


def _verify_catalog_belongs_to_source(source_id: str, catalog_name: str) -> dict[str, Any] | None:
    """Refuse a catalog delete when the catalog names a different source.

    ``delete_lambda_catalog`` deletes by name with no ownership check, and the
    registration-time check it relies on stopped discriminating once one connector Lambda
    came to serve every source of a sub-type: that check compares the set of handler ARNs,
    which is identical for every such catalog. The ``coa:sourceId`` tag written at create
    is the replacement, and this is where it is read.

    An UNTAGGED catalog proceeds — it was either registered by the ``CUSTOM_CONNECTOR``
    path, which does not tag, or it predates tagging, and refusing it would make every
    pre-tagging source undeletable.

    Returns an error response, or ``None`` when the delete may proceed.
    """
    try:
        tagged = catalog_source_id(catalog_name)
    except AthenaCatalogError:
        # Not swallowed into "untagged": a throttle or missing
        # athena:ListTagsForResource grant would switch the verification off when
        # it is least trustworthy. The grant is a hard dependency: without it
        # every Databricks source is undeletable, and so is its namespace.
        logger.exception("athena_data_catalog_tag_read_failed", source_id=source_id, catalog_name=catalog_name)
        return api_response(
            500,
            {"error": "Could not verify the Athena data catalog before removing it; deletion not completed"},
        )
    if tagged and tagged != source_id:
        logger.error(
            "athena_data_catalog_owned_by_another_source",
            source_id=source_id,
            catalog_name=catalog_name,
            tagged_source_id=tagged,
        )
        return api_response(
            500,
            {
                "error": (
                    "The Athena data catalog for this source is registered to a different source; refusing to remove it"
                )
            },
        )
    return None


# Pages of the sources table the reference count below will read before it gives
# up. A filtered scan returns at most 1 MB of pre-filter items per page, so this
# is a bound on work, not on matches — and on a table large enough to exceed it
# the answer "unknown" is the safe one anyway.
_GLUE_DB_REFERENCE_SCAN_MAX_PAGES = 20


def _glue_database_referenced_elsewhere(*, namespace_id: str, source_id: str, database_name: str) -> bool | None:
    """Does any OTHER source still catalog this local Glue database? ``None`` = unknown.

    The native grant is keyed on (serve runtime role, database), so sources in
    several namespaces can share one; revoking on the first delete would
    un-query the rest. A scan, because every GSI on the table is partitioned by
    ``namespaceId``.

    Callers treat ``None`` (scan error, or more pages than the budget) as "still
    referenced" and keep the grant: a leftover permission is reachable by
    nothing, while a wrong revoke breaks a working namespace.
    """
    expression_values = {
        ":src_prefix": "SRC#",
        ":database": database_name,
        ":sub_type": SourceSubType.GLUE_DATABASE.value,
        ":pk": f"NS#{namespace_id}",
        ":sk": f"SRC#{source_id}",
    }
    start_key: dict[str, Any] | None = None
    for _ in range(_GLUE_DB_REFERENCE_SCAN_MAX_PAGES):
        try:
            page = _get_dao().scan(
                filter_expression=(
                    "begins_with(SK, :src_prefix) AND athenaDatabase = :database "
                    "AND sourceSubType = :sub_type AND NOT (PK = :pk AND SK = :sk)"
                ),
                expression_values=expression_values,
                exclusive_start_key=start_key,
            )
        except (ClientError, BotoCoreError):
            logger.exception(
                "glue_database_reference_scan_failed",
                source_id=source_id,
                namespace_id=namespace_id,
            )
            return None
        if page.items:
            return True
        start_key = page.last_evaluated_key
        if not start_key:
            return False
    logger.warning(
        "glue_database_reference_scan_truncated",
        source_id=source_id,
        namespace_id=namespace_id,
        pages=_GLUE_DB_REFERENCE_SCAN_MAX_PAGES,
    )
    return None


def _federation_provisioner_session(*, session_prefix: str, source_id: str) -> boto3.Session:
    """Assume the federation provisioner role and return a session for it.

    Shared by the federated teardown and the native grant revoke; the sources
    API holds neither Lake Formation admin nor DROP on a federated catalog.
    """
    creds = (
        _get_sts()
        .assume_role(
            RoleArn=_FEDERATION_PROVISIONER_ROLE_ARN,
            RoleSessionName=f"{session_prefix}-{source_id}"[:64],
        )
        .get("Credentials")
    )
    if not creds:
        raise RuntimeError("AssumeRole returned no Credentials")
    return boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=_AWS_REGION,
    )


def _revoke_native_lf_grant(*, item: dict[str, Any], namespace_id: str, source_id: str) -> None:
    """Take back the native Lake Formation grant a GLUE_DATABASE source's scan made.

    Best-effort: it never fails the delete. Once the row is gone nothing reaches
    the permission (serve's SQL scope comes from source rows), so an undeletable
    source would be the worse outcome.

    Gated on the row's ``queryable``, not its ``catalogId``. Discovery sets it
    ``True`` only for a source declaring this account's root catalog, and the
    federation step then records the grant's outcome, so it marks a row this
    deployment granted (or is about to grant) for, including a legacy
    foreign-``catalogId`` row granted before the gate. A row with ``queryable:
    False`` never caused a grant; revoking for it would let any namespace strip
    the serve runtime's permissions off any local database just by naming it in
    a source and deleting that source.
    """
    database_name = item.get("athenaDatabase") or ""
    if not database_name or not _FEDERATION_PROVISIONER_ROLE_ARN:
        return
    if item.get("queryable") is not True:
        logger.info(
            "lf_native_revoke_withheld",
            source_id=source_id,
            database=database_name,
            reason="no_grant_recorded_for_this_source",
        )
        return
    referenced = _glue_database_referenced_elsewhere(
        namespace_id=namespace_id, source_id=source_id, database_name=database_name
    )
    if referenced is not False:
        logger.info(
            "lf_native_revoke_withheld",
            source_id=source_id,
            database=database_name,
            reason="still_referenced" if referenced else "reference_count_unavailable",
        )
        return
    try:
        admin_session = _federation_provisioner_session(session_prefix="revoke", source_id=source_id)
        # Through the assumed session: the parameter is readable by the federation
        # provisioner role, which is also the only principal that can revoke what
        # it granted, so one set of credentials covers both halves.
        principal_arn = ""
        if _CONSUMER_QUERY_ROLE_SSM_PARAM:
            principal_arn = (
                admin_session.client("ssm", region_name=_AWS_REGION)
                .get_parameter(Name=_CONSUMER_QUERY_ROLE_SSM_PARAM)["Parameter"]["Value"]
                .strip()
            )
        if not principal_arn:
            logger.warning(
                "lf_native_revoke_skipped",
                source_id=source_id,
                reason="consumer_role_unresolved",
                param=_CONSUMER_QUERY_ROLE_SSM_PARAM,
            )
            return
        revoked = revoke_consumer_select_native(
            database_name=database_name,
            principal_arn=principal_arn,
            session=admin_session,
        )
        if revoked:
            logger.info("lf_native_revoke_on_delete", source_id=source_id, database=database_name, revoked=True)
        else:
            # WARNING, not INFO: the row is about to go away, so this log line is
            # the only remaining record that a permission was left behind on a
            # database nothing references any more.
            logger.warning(
                "lf_native_revoke_on_delete_incomplete",
                source_id=source_id,
                database=database_name,
            )
    except Exception:
        # Logged, not raised: see the docstring on why this must not fail the delete.
        logger.exception(
            "lf_native_revoke_on_delete_failed",
            source_id=source_id,
            database=database_name,
        )


def _handle_delete(namespace_id: str, source_id: str, context: Any = None) -> dict[str, Any]:
    try:
        item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("ddb_get_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    if not item:
        return api_response(404, {"error": f"Source '{source_id}' not found"})

    # The secret stays bound to this source's server after the source is gone.
    error = _remember_secret_binding(item, namespace_id)
    if error:
        return error

    source_type = item.get("sourceType", "")
    current_status = item.get("status", "")

    if source_type == SourceType.DOCUMENTS:
        if current_status == SourceStatus.DELETING:
            return api_response(202, {"sourceId": source_id, "status": current_status})
        if current_status in SOURCE_ACTIVE_STATUSES:
            return api_response(
                409,
                {
                    "error": (
                        f"Source '{source_id}' has active ingestion (status: '{current_status}'). Wait before deleting."
                    ),
                    "sourceId": source_id,
                    "status": current_status,
                },
            )
        now = _now_iso()
        # Each deletion attempt owns a fresh deletionRunId. The workflow's
        # DELETE_FAILED write and its record delete both
        # require it, so a late failure of an earlier attempt cannot mark a retried
        # deletion failed or delete a row that a newer attempt owns. Removing
        # currentRunId closes every ingestion write fence on the way out.
        deletion_run_id = str(uuid.uuid4())
        source_key = {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}
        try:
            _get_dao().update(
                source_key,
                {"status": SourceStatus.DELETING, "updatedAt": now, "deletionRunId": deletion_run_id},
                remove_fields=["currentRunId"],
                **_DOC_TO_DELETING_GUARD,
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                latest = _get_dao().get(source_key, consistent_read=True)
                latest_status = (latest or {}).get("status", "")
                if latest and latest_status != SourceStatus.DELETING and latest_status in SOURCE_ACTIVE_STATUSES:
                    return api_response(
                        409,
                        {
                            "error": (
                                f"Source '{source_id}' has active ingestion (status: '{latest_status}'). "
                                "Wait before deleting."
                            ),
                            "sourceId": source_id,
                            "status": latest_status,
                        },
                    )
                if latest and latest_status != SourceStatus.DELETING:
                    # The status changed between the read and the write (for
                    # example a stop's removal finished); nothing was deleted.
                    return api_response(
                        409,
                        {
                            "error": f"Source '{source_id}' changed while the delete was accepted; retry.",
                            "sourceId": source_id,
                            "status": latest_status,
                        },
                    )
                return api_response(202, {"sourceId": source_id, "status": SourceStatus.DELETING})
            logger.exception("ddb_update_failed", source_id=source_id)
            return api_response(500, {"error": "Internal server error"})

        if _DELETION_STATE_MACHINE_ARN:
            sfn_input = json.dumps(
                {
                    "namespace_id": namespace_id,
                    "doc_source_id": source_id,
                    "deletion_run_id": deletion_run_id,
                    "tenant_id": item.get("tenantId", to_graphrag_tenant_id(namespace_id)),
                    "bucket_name": _BUCKET_NAME,
                    "source_type": item.get("docSourceType", "upload"),
                    "s3_prefixes": item.get("s3Prefixes", []),
                }
            )
            try:
                _get_sfn().start_execution(
                    stateMachineArn=_DELETION_STATE_MACHINE_ARN,
                    name=f"delete-{source_id}-{int(datetime.now(UTC).timestamp())}",
                    input=sfn_input,
                )
            except ClientError:
                logger.exception("sfn_start_failed", source_id=source_id, deletion_run_id=deletion_run_id)
                try:
                    _get_dao().update(
                        source_key,
                        {
                            "status": SourceStatus.DELETE_FAILED,
                            "errorMessage": "Failed to start deletion pipeline",
                        },
                        # Same fence as the workflow's DELETE_FAILED write. The
                        # deletionRunId stays, as it does there; the next DELETE
                        # replaces it with its own.
                        condition="#status = :deleting AND #delete_run = :delete_run",
                        condition_values={":deleting": SourceStatus.DELETING, ":delete_run": deletion_run_id},
                        condition_names={"#status": "status", "#delete_run": "deletionRunId"},
                    )
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                        # The source is no longer DELETING under this attempt:
                        # another deletion run owns it, or its record is gone.
                        # Nothing to record; the caller's delete still failed.
                        logger.warning(
                            "delete_failed_write_superseded", source_id=source_id, deletion_run_id=deletion_run_id
                        )
                    else:
                        logger.exception(
                            "ddb_update_delete_failed_status_failed",
                            source_id=source_id,
                            deletion_run_id=deletion_run_id,
                        )
                return api_response(500, {"error": "Internal server error"})

        # Decrement the namespace sourceCount as soon as the source
        # transitions to DELETING. The actual S3 / KG cleanup is asynchronous,
        # but from the user's perspective the source is gone. The counter
        # decrement is best-effort — see ``adjust_namespace_source_count``.
        # Skip it when the source was already counted out by a prior attempt
        # (retry after DELETE_FAILED), so a retried delete does not drift the count.
        if current_status not in _ALREADY_DECREMENTED_STATUSES:
            adjust_namespace_source_count(namespace_id, SourceType.DOCUMENTS, -1)

        return api_response(202, {"sourceId": source_id, "status": SourceStatus.DELETING})

    else:  # DATABASE
        sub_type = item.get("sourceSubType", "")
        if current_status in SOURCE_ACTIVE_STATUSES:
            return api_response(
                409,
                {
                    "error": (
                        f"Source '{source_id}' has an active scan (status: '{current_status}'). Wait before deleting."
                    ),
                    "sourceId": source_id,
                    "status": current_status,
                },
            )

        # Every teardown below works from this name, derived from the source id
        # rather than read off the row, so a stored value cannot redirect a delete.
        expected_name = derive_catalog_name(source_id)

        # A connector-backed source owns a top-level LAMBDA-type Athena data
        # catalog, removed with a plain athena:DeleteDataCatalog. This must run
        # BEFORE the federated-teardown block below, which must exclude these
        # sub-types: a Lambda catalog also populates `athenaDataCatalogName`, and
        # glue.delete_catalog would no-op while reporting success. A failure
        # answers 500 because the row is the only handle on the catalog.
        #
        # The parameter name is resolved before the catalog is destroyed: it comes
        # from an environment variable, and discovering it absent afterwards would
        # orphan the parameter and make every retry fail.
        databricks_parameter_name = ""
        if sub_type == SourceSubType.DATABRICKS_SQL_WAREHOUSE:
            try:
                databricks_parameter_name = config_parameter_name(expected_name)
            except DatabricksConfigError:
                logger.exception(
                    "databricks_config_parameter_name_unresolved",
                    source_id=source_id,
                    catalog_name=expected_name,
                )
                return api_response(
                    500,
                    {
                        "error": (
                            "Cannot determine this source's connector configuration parameter, so "
                            "deleting it would leave one behind; deletion not attempted"
                        )
                    },
                )

        if sub_type in CONNECTOR_BACKED_SUB_TYPES:
            # Scoped to the sub-type whose CREATE writes the tag. For CUSTOM_CONNECTOR it
            # would spend a ListTagsForResource to learn nothing, and would turn a missing
            # athena:ListTagsForResource grant into a 500 on every existing source's delete.
            if sub_type == SourceSubType.DATABRICKS_SQL_WAREHOUSE:
                error = _verify_catalog_belongs_to_source(source_id, expected_name)
                if error:
                    return error
            try:
                delete_lambda_catalog(catalog_name=expected_name)
            except AthenaCatalogError:
                logger.exception(
                    "athena_data_catalog_delete_failed",
                    source_id=source_id,
                    catalog_name=expected_name,
                )
                return api_response(
                    500,
                    {"error": "Failed to remove the Athena data catalog; deletion not completed"},
                )

        # The connector configuration parameter is removed after the catalog and
        # before the record. A failure answers 500 and the row stays until the
        # parameter is gone, since nothing else would clean up an orphan.
        if databricks_parameter_name:
            try:
                delete_config_parameter(parameter_name=databricks_parameter_name)
            except DatabricksConfigError:
                logger.exception(
                    "databricks_config_parameter_delete_failed",
                    source_id=source_id,
                    catalog_name=expected_name,
                )
                return api_response(
                    500,
                    {"error": "Failed to remove the connector configuration; deletion not completed"},
                )

        # Teardown of any Glue federated catalog / connection provisioned for this
        # source. Dropping an LF-governed catalog requires the federation
        # provisioner's Lake Formation admin role, so it is assumed here. A failure
        # blocks the DDB delete (HTTP 500) so the row remains and the delete can be
        # retried instead of orphaning billable resources.
        #
        # The names are derived from the source id, never trusted from the row: the
        # assumed role is a data-lake admin scoped to the deployment-wide
        # `{sanitizedPrefix}ds_*` window, so a seeded name could drop another
        # namespace's catalog. A stored name that differs from the derived one is
        # logged and skipped; that can orphan a resource if RESOURCE_PREFIX changed,
        # which is the safer way to fail.
        stored_conn = item.get("glueConnectionName") or ""
        stored_cat = item.get("athenaDataCatalogName") or ""
        unexpected = sorted({n for n in (stored_conn, stored_cat) if n and n != expected_name})
        if unexpected:
            logger.warning(
                "federated_teardown_skipped_name_not_derived",
                source_id=source_id,
                namespace_id=namespace_id,
                expected_name=expected_name,
                stored_names=unexpected,
            )
        glue_conn = stored_conn if stored_conn == expected_name else None
        athena_cat = stored_cat if stored_cat == expected_name else None
        # A positive membership test, so a future sub-type fails closed: a
        # Lambda-backed catalog must not reach glue.delete_catalog. `or not sub_type`
        # covers legacy JDBC rows that predate the attribute and may own a Glue
        # catalog, connection and Lake Formation registration. Tested separately
        # so `""` is not a recognised sub-type elsewhere.
        if (
            (sub_type in FEDERATED_TEARDOWN_SUB_TYPES or not sub_type)
            and (glue_conn or athena_cat)
            and _FEDERATION_PROVISIONER_ROLE_ARN
        ):
            try:
                admin_session = _federation_provisioner_session(session_prefix="delete", source_id=source_id)
                cleanup_federated_resources(
                    glue_connection_name=glue_conn,
                    athena_catalog_name=athena_cat,
                    session=admin_session,
                )
            except Exception:
                logger.exception(
                    "federated_resources_cleanup_failed",
                    source_id=source_id,
                    glue_connection_name=glue_conn,
                    athena_catalog_name=athena_cat,
                )
                return api_response(
                    500,
                    {"error": "Failed to clean up federated query resources; deletion not completed"},
                )

        # Here and not in the worker: the revoke needs the row's `athenaDatabase`
        # and a reference count taken while this source still exists, and the
        # worker is handed only ids and the catalog name. It runs after the
        # federated teardown because a teardown that fails answers 500 and the
        # source stays — revoking its grant first would leave a surviving source
        # unqueryable.
        if sub_type == SourceSubType.GLUE_DATABASE.value:
            _revoke_native_lf_grant(item=item, namespace_id=namespace_id, source_id=source_id)

        # Before the handoff: the source sits DELETING for as long as teardown
        # takes, and a trigger firing then rescans a dying source.
        _delete_rescan_schedule(source_id)
        _disable_event_rule(source_id)

        # Everything above had to be synchronous. What remains is unbounded (one
        # DataZone delete_asset per table), so hand it to the deletion worker and
        # answer 202, as the DOCUMENTS branch does with its state machine.
        if _SOURCE_DELETE_QUEUE_URL:
            now = _now_iso()
            try:
                _get_dao().update(
                    {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
                    {"status": SourceStatus.DELETING, "updatedAt": now},
                    **_TO_DELETING_GUARD,
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                    # Already handed off by an earlier call — idempotent.
                    return api_response(202, {"sourceId": source_id, "status": SourceStatus.DELETING})
                logger.exception("ddb_update_failed", source_id=source_id)
                return api_response(500, {"error": "Internal server error"})

            try:
                _get_sqs().send_message(
                    QueueUrl=_SOURCE_DELETE_QUEUE_URL,
                    MessageBody=json.dumps(
                        {
                            "namespace_id": namespace_id,
                            "source_id": source_id,
                            "sub_type": sub_type,
                            "catalog_name": expected_name,
                        }
                    ),
                )
            except ClientError:
                # The row stays DELETING with no worker coming, which is a lie.
                # Mark it DELETE_FAILED so the source is visibly stuck and can be
                # retried, rather than silently frozen mid-delete.
                logger.exception("source_delete_enqueue_failed", source_id=source_id)
                try:
                    _get_dao().update(
                        {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
                        {
                            "status": SourceStatus.DELETE_FAILED,
                            "errorMessage": "Failed to start deletion cleanup",
                        },
                        condition="attribute_exists(PK)",
                    )
                except ClientError as exc:
                    if _is_condition_failure(exc):
                        logger.warning("delete_failed_write_source_gone", source_id=source_id)
                    else:
                        logger.exception("ddb_update_delete_failed_status_failed", source_id=source_id)
                return api_response(500, {"error": "Internal server error"})

            if current_status not in _ALREADY_DECREMENTED_STATUSES:
                adjust_namespace_source_count(namespace_id, SourceType.DATABASE, -1)
            return api_response(202, {"sourceId": source_id, "status": SourceStatus.DELETING})

        # No queue configured (local runs, or the worker is not wired): finish
        # inline, so a missing async target does not stop deletion working.
        if not finish_database_source_deletion(namespace_id, source_id, sub_type, expected_name, context):
            return api_response(500, {"error": "Internal server error"})
        if current_status not in _ALREADY_DECREMENTED_STATUSES:
            adjust_namespace_source_count(namespace_id, SourceType.DATABASE, -1)
        return api_response(200, {"sourceId": source_id, "status": SourceStatus.DELETED})


def finish_database_source_deletion(
    namespace_id: str,
    source_id: str,
    sub_type: str,
    catalog_name: str,
    context: Any = None,
) -> bool:
    """Run the unbounded tail of a database-source delete. Returns success.

    Shared by the synchronous fallback in :func:`_handle_delete` and by the
    deletion worker. Assets and scan jobs go first and the row last, because the
    row is the only handle on this source. A raised cleanup error is caught, but
    a DataZone cleanup that reports itself INCOMPLETE keeps the row and returns
    ``False`` so the caller retries. A DDB row-delete failure also fails the call.
    """
    # First, so every attempt removes the triggers, including one that ends
    # DELETE_FAILED. A PUT that read the source live before it went DELETING can
    # have re-armed one after the handler's teardown. A failed teardown does not
    # keep the row: the next tick or event finds the source gone or dying
    # (DELETING, DELETE_FAILED) and reaps the trigger.
    schedule_removed = _delete_rescan_schedule(source_id)
    rule_removed = _disable_event_rule(source_id)
    if not (schedule_removed and rule_removed):
        logger.error(
            "source_delete_trigger_teardown_incomplete",
            source_id=source_id,
            namespace_id=namespace_id,
            schedule_removed=schedule_removed,
            rule_removed=rule_removed,
        )

    assets_complete = True
    try:
        removed, assets_complete = _delete_source_datazone_assets(namespace_id, source_id, context)
        logger.info(
            "datazone_assets_deleted",
            source_id=source_id,
            count=removed,
            complete=assets_complete,
        )
    except Exception:
        # A raised error means we cannot know how much was cleaned — treat it as
        # incomplete so the row is kept and the delete retried.
        assets_complete = False
        logger.exception(
            "datazone_asset_cleanup_failed",
            source_id=source_id,
            namespace_id=namespace_id,
        )

    # Schema: PK=SRC#{sourceId}, SK=<ISO timestamp>. Otherwise orphaned in
    # source-scan-jobs until namespace deletion sweeps the ByNamespace GSI.
    try:
        removed_jobs = _delete_source_scan_jobs(source_id)
        logger.info("scan_jobs_deleted", source_id=source_id, count=removed_jobs)
    except Exception:
        logger.exception("scan_job_cleanup_failed", source_id=source_id)

    # Keep the row if DataZone cleanup did not finish: it is the only handle on
    # the surviving assets. Scan-job cleanup failing does NOT block; those are
    # swept at namespace deletion off the ByNamespace GSI.
    if not assets_complete:
        logger.warning(
            "source_delete_row_retained_assets_incomplete",
            source_id=source_id,
            namespace_id=namespace_id,
        )
        return False

    # Release the namespace's claim on the catalog name before the row goes.
    # Best-effort: a surviving claim only keeps a deleted catalog attributed to
    # this namespace. Keyed on the sub-types whose CREATE claims a name.
    if sub_type in PLATFORM_CATALOG_CLAIM_SUB_TYPES:
        with contextlib.suppress(ClientError):
            release_platform_catalog(_get_dao(), catalog_name=catalog_name)
    claim_pk = _graph_cluster_claim_of(namespace_id, source_id, sub_type)
    if claim_pk is None:
        # Without the note the claim could never be released: keep the row so a retry reads it again.
        return False

    try:
        _get_dao().delete({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("ddb_delete_failed", source_id=source_id)
        return False

    _release_graph_cluster_claim(namespace_id, source_id, claim_pk)
    return True


def _graph_cluster_claim_of(namespace_id: str, source_id: str, sub_type: str) -> str | None:
    """The cluster claim a graph source notes, read before its row goes; ``""`` for any other source.

    ``None`` when the note cannot be read: the caller keeps the row, so the claim is not orphaned.
    """
    if sub_type not in GRAPH_BACKED_SUB_TYPES:
        return ""
    try:
        item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}, consistent_read=True) or {}
    except (ClientError, BotoCoreError):
        logger.warning("graph_cluster_claim_read_failed", source_id=source_id, namespace_id=namespace_id)
        return None
    claim_pk = item.get(GRAPH_CLUSTER_CLAIM_ATTR)
    # isinstance narrows for mypy, which reads coa_common (no py.typed) as untyped.
    return claim_pk if isinstance(claim_pk, str) and is_graph_cluster_claim_pk(claim_pk) else ""


def _release_graph_cluster_claim(namespace_id: str, source_id: str, claim_pk: str) -> None:
    """Release the namespace's claim on a Neptune cluster once its last graph source there is gone. Best-effort.

    Runs after the row delete, so two sources deleted at once cannot each keep the claim for the other; both may
    release, which the delete's condition on the namespace makes harmless. The claim is read before the sources,
    so a source approved in between (a new approval token) keeps it.
    """
    if not claim_pk:
        return
    dao = _get_dao()
    try:
        claim = dao.get({"PK": claim_pk, "SK": GRAPH_CLUSTER_CLAIM_SK}, consistent_read=True)
        if _other_source_holds_claim(dao, namespace_id, source_id, claim_pk):
            return
        dao.transact_write([graph_cluster_claim_release(_SOURCES_TABLE, claim_pk, namespace_id, claim)])
    except ClientError as exc:
        cancelled = exc.response.get("CancellationReasons") or []
        if any(r.get("Code") == "ConditionalCheckFailed" for r in cancelled):
            logger.info("graph_cluster_claim_kept", source_id=source_id, namespace_id=namespace_id)
        else:
            logger.warning("graph_cluster_claim_release_failed", source_id=source_id, namespace_id=namespace_id)
    except BotoCoreError:
        logger.warning("graph_cluster_claim_release_failed", source_id=source_id, namespace_id=namespace_id)


def _other_source_holds_claim(dao: DynamoDBDAO, namespace_id: str, source_id: str, claim_pk: str) -> bool:
    start: dict[str, Any] | None = None
    while True:
        page = dao.query(
            QueryParams(
                key_condition="PK = :pk AND begins_with(SK, :prefix)",
                expression_values={":pk": f"NS#{namespace_id}", ":prefix": "SRC#"},
                exclusive_start_key=start,
                # A lagging replica could miss a source's claim note and let the release delete a claim in use.
                consistent_read=True,
            )
        )
        if any(i.get(GRAPH_CLUSTER_CLAIM_ATTR) == claim_pk and i.get("sourceId") != source_id for i in page.items):
            return True
        start = page.last_evaluated_key
        if not start:
            return False


# ---------------------------------------------------------------------------
# STOP (document ingestion)
# ---------------------------------------------------------------------------

# A document run can be stopped while it is queued or running. STOPPING and
# DELETING are active too, but neither has an ingestion left to stop.
_STOPPABLE_INGESTION_STATUSES: tuple[str, ...] = (
    SourceStatus.REGISTERED,
    SourceStatus.SCANNING,
    SourceStatus.SCANNING_ENTITY_EXTRACTION,
    SourceStatus.SCANNING_KG_BUILD,
)
# Statuses in which a stop of the same run restarts the cleanup.
_STOP_CLEANUP_STATUSES: tuple[str, ...] = (SourceStatus.STOPPING, SourceStatus.STOP_FAILED)
# Written by a stop; a rescan, which starts a new run, removes them.
_STOP_FIELDS: tuple[str, ...] = (
    "stopClientRequestToken",
    "stopRequestDigest",
    "stopResponse",
    "stopRequestedAt",
    "stopCleanupAttempt",
)
_STOP_TOKEN_NAMES: dict[str, str] = {**RUN_FENCE_NAMES, "#status": "status", "#stop_token": "stopClientRequestToken"}


def _stop_request_digest(expected_run_id: str, expected_generation: int) -> str:
    """SHA-256 of the canonical request, so a reused token with a different run is caught."""
    canonical = json.dumps(
        {"expectedGeneration": expected_generation, "expectedRunId": expected_run_id},
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _stop_response(source_id: str, run_id: str, generation: int) -> dict[str, Any]:
    return {"sourceId": source_id, "status": SourceStatus.STOPPING, "runId": run_id, "generation": generation}


def _stop_exact_execution(execution_arn: str, source_id: str, run_id: str, generation: int) -> bool:
    """Stop the run's own workflow execution. An execution that already ended counts as stopped."""
    try:
        _get_sfn().stop_execution(
            executionArn=execution_arn,
            error="StoppedByUser",
            cause=f"Ingestion run {run_id} generation {generation} stopped via API",
        )
    except ClientError as exc:
        error = exc.response.get("Error", {})
        code = error.get("Code")
        message = str(error.get("Message", "")).lower()
        if code == "ExecutionDoesNotExist" or (
            code == "ValidationException" and ("not running" in message or "not in a running state" in message)
        ):
            return True
        logger.exception("sfn_stop_failed", source_id=source_id, run_id=run_id, generation=generation)
        return False
    return True


def _finalize_stop_status(
    dao: DynamoDBDAO,
    source_key: dict[str, str],
    source_id: str,
    run_id: str,
    generation: int,
    request_token: str,
) -> dict[str, Any] | None:
    """Move an accepted stop to ``STOPPING`` and retire its run.

    Returns the source item as stored afterwards, or ``None`` when the source no
    longer belongs to this stop. A retry after an earlier call already moved it
    on finds it in ``STOPPING``, ``SCAN_STOPPED`` or ``STOP_FAILED`` and returns it.
    """
    stoppable_values = {f":stoppable_{i}": status for i, status in enumerate(_STOPPABLE_INGESTION_STATUSES)}
    try:
        dao.update(
            source_key,
            {"status": SourceStatus.STOPPING, "stopCleanupAttempt": 1},
            add_to_sets={"retiredRunIds": {run_id}},
            condition=(
                "#run = :run AND #generation = :generation AND #cancel = :requested "
                f"AND #stop_token = :stop_token AND #status IN ({', '.join(stoppable_values)})"
            ),
            condition_values={
                ":run": run_id,
                ":generation": generation,
                ":requested": CANCELLATION_STATE_REQUESTED,
                ":stop_token": request_token,
                **stoppable_values,
            },
            condition_names=_STOP_TOKEN_NAMES,
        )
    except ClientError as exc:
        if not _is_condition_failure(exc):
            logger.exception("ddb_stop_finalize_failed", source_id=source_id, run_id=run_id, generation=generation)
            return None
    latest = dao.get(source_key, consistent_read=True)
    if (
        latest
        and latest.get("status") in (SourceStatus.STOPPING, SourceStatus.SCAN_STOPPED, SourceStatus.STOP_FAILED)
        and latest.get("currentRunId") == run_id
        and int(latest.get("ingestionGeneration") or 0) == generation
        and latest.get("stopClientRequestToken") == request_token
    ):
        return latest
    logger.warning("stop_finalize_superseded", source_id=source_id, run_id=run_id, generation=generation)
    emit_metric(_METRIC_NAMESPACE, "FencedWriteRejected", 1, "Count", Writer="StopApi")
    return None


def _cleanup_execution_arn(name: str) -> str:
    """ARN of the run cleanup execution called ``name``."""
    return f"{_RUN_CLEANUP_STATE_MACHINE_ARN.replace(':stateMachine:', ':execution:', 1)}:{name}"


def _advance_stop_cleanup_attempt(
    dao: DynamoDBDAO, source_key: dict[str, str], source_id: str, run_id: str, generation: int, attempt: int
) -> dict[str, Any] | None:
    """Move a ``STOPPING`` source whose cleanup attempt closed to the next attempt.

    Fenced on the source still being ``STOPPING`` this run under ``attempt``, so
    a concurrent caller advances it once. Returns the source as stored after.
    """
    try:
        dao.update(
            source_key,
            {"stopCleanupAttempt": attempt + 1},
            condition=(
                "#run = :run AND #generation = :generation AND #cancel = :requested "
                "AND #status = :stopping AND #attempt = :attempt"
            ),
            condition_values={
                ":run": run_id,
                ":generation": generation,
                ":requested": CANCELLATION_STATE_REQUESTED,
                ":stopping": SourceStatus.STOPPING,
                ":attempt": attempt,
            },
            condition_names={**RUN_FENCE_NAMES, "#status": "status", "#attempt": "stopCleanupAttempt"},
        )
    except ClientError as exc:
        if not _is_condition_failure(exc):
            logger.exception("ddb_stop_advance_attempt_failed", source_id=source_id, run_id=run_id, attempt=attempt)
            return None
    return dao.get(source_key, consistent_read=True)


def _start_stop_cleanup(namespace_id: str, source_id: str, item: dict[str, Any], dao: DynamoDBDAO) -> bool:
    """Start (or re-attach to) the run cleanup execution of a STOPPING source.

    The name is derived from run, generation and cleanup attempt and the input
    only from stored values, so a second start while the attempt is running
    returns that execution. ``ExecutionAlreadyExists`` means the attempt's
    execution already closed. If it closed and the source is still STOPPING
    under that attempt, its outcome never reached the source (a status event
    is delivered best effort, and the reaper can fail), so the source moves to
    the next attempt and that one is started: STOPPING always ends.
    """
    started = _try_start_stop_cleanup(namespace_id, source_id, item, dao)
    if not started:
        # The source stays STOPPING with no cleanup running until the run is
        # stopped again; the alarm on this metric is what notices.
        emit_metric(_METRIC_NAMESPACE, "RunCleanupStartFailed", 1, "Count")
    return started


def _try_start_stop_cleanup(namespace_id: str, source_id: str, item: dict[str, Any], dao: DynamoDBDAO) -> bool:
    if not _RUN_CLEANUP_STATE_MACHINE_ARN:
        logger.error("run_cleanup_state_machine_not_configured", source_id=source_id)
        return False
    for _ in range(2):
        run_id = str(item["currentRunId"])
        generation = int(item["ingestionGeneration"])
        attempt = int(item.get("stopCleanupAttempt") or 1)
        name = stop_cleanup_execution_name(run_id, generation, attempt)
        sfn_input = {
            "namespace_id": namespace_id,
            "doc_source_id": source_id,
            "tenant_id": item.get("tenantId") or to_graphrag_tenant_id(namespace_id),
            "run_id": run_id,
            "ingestion_generation": generation,
            "cleanup_attempt": attempt,
            "bucket_name": _BUCKET_NAME,
            "stop_requested_at": item.get("stopRequestedAt", ""),
        }
        try:
            _get_sfn().start_execution(
                stateMachineArn=_RUN_CLEANUP_STATE_MACHINE_ARN,
                name=name,
                input=json.dumps(sfn_input, sort_keys=True),
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ExecutionAlreadyExists":
                logger.exception("run_cleanup_start_failed", source_id=source_id, run_id=run_id, attempt=attempt)
                return False
        else:
            logger.info(
                "run_cleanup_started", source_id=source_id, run_id=run_id, generation=generation, attempt=attempt
            )
            return True
        try:
            closed = _get_sfn().describe_execution(executionArn=_cleanup_execution_arn(name))["status"] != "RUNNING"
        except ClientError:
            logger.exception("run_cleanup_describe_failed", source_id=source_id, run_id=run_id, attempt=attempt)
            return False
        if not closed:
            logger.info("run_cleanup_already_running", source_id=source_id, run_id=run_id, attempt=attempt)
            return True
        logger.warning("run_cleanup_attempt_closed_unrecorded", source_id=source_id, run_id=run_id, attempt=attempt)
        source_key = {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}
        latest = _advance_stop_cleanup_attempt(dao, source_key, source_id, run_id, generation, attempt)
        if latest is None:
            return False
        if (
            latest.get("status") != SourceStatus.STOPPING
            or latest.get("currentRunId") != run_id
            or int(latest.get("ingestionGeneration") or 0) != generation
        ):
            # The outcome landed meanwhile (SCAN_STOPPED or STOP_FAILED), or the
            # source moved on; there is nothing left to start.
            return True
        item = latest
    logger.error("run_cleanup_restart_exhausted", source_id=source_id)
    return False


def _restart_stop_cleanup(
    dao: DynamoDBDAO, source_key: dict[str, str], item: dict[str, Any], namespace_id: str, source_id: str
) -> dict[str, Any]:
    """A stop on ``STOPPING`` or ``STOP_FAILED`` with the same run (re)starts the cleanup.

    From ``STOP_FAILED`` the source returns to ``STOPPING`` under the next cleanup
    attempt, which fences out any late write of the failed one. From ``STOPPING``
    the current attempt is started again, which is a no-op while it runs and
    recovers a cleanup whose start failed.
    """
    run_id = str(item["currentRunId"])
    generation = int(item["ingestionGeneration"])
    if item.get("status") == SourceStatus.STOP_FAILED:
        attempt = int(item.get("stopCleanupAttempt") or 1)
        try:
            dao.update(
                source_key,
                {"status": SourceStatus.STOPPING, "stopCleanupAttempt": attempt + 1},
                remove_fields=["errorMessage"],
                condition=(
                    "#run = :run AND #generation = :generation AND #cancel = :requested "
                    "AND #status = :stop_failed AND #attempt = :attempt"
                ),
                condition_values={
                    ":run": run_id,
                    ":generation": generation,
                    ":requested": CANCELLATION_STATE_REQUESTED,
                    ":stop_failed": SourceStatus.STOP_FAILED,
                    ":attempt": attempt,
                },
                condition_names={**RUN_FENCE_NAMES, "#status": "status", "#attempt": "stopCleanupAttempt"},
            )
        except ClientError as exc:
            if not _is_condition_failure(exc):
                logger.exception("ddb_stop_restart_failed", source_id=source_id, run_id=run_id)
                return api_response(500, {"error": "Internal server error"})
        item = dao.get(source_key, consistent_read=True) or {}
        if (
            item.get("status") not in _STOP_CLEANUP_STATUSES
            or item.get("currentRunId") != run_id
            or int(item.get("ingestionGeneration") or 0) != generation
        ):
            return api_response(
                409,
                {
                    "code": "RUN_CHANGED",
                    "error": "The source changed while the stop request was being accepted.",
                    "sourceId": source_id,
                },
                modeled_error_headers(409),
            )
        if item.get("status") == SourceStatus.STOP_FAILED:
            # A concurrent restart lost to another that already failed again.
            return api_response(500, {"error": "Internal server error"})
    if not _start_stop_cleanup(namespace_id, source_id, item, dao):
        return api_response(500, {"error": "Internal server error"})
    return api_response(202, _stop_response(source_id, run_id, generation))


def _handle_stop_ingestion(event: dict[str, Any], namespace_id: str, source_id: str) -> dict[str, Any]:
    """Stop the exact document ingestion run the caller observed.

    In order: read the source strongly; replay a request token already used;
    require the observed run, an active ingestion and a registered execution;
    record ``cancellationState = REQUESTED`` durably, which fences every later
    write of the run; stop the exact execution; move the source to ``STOPPING``
    with its run retired; start the run cleanup workflow; answer ``202``. The
    cleanup ends the source in ``SCAN_STOPPED`` or ``STOP_FAILED``.
    """
    from coa_control_plane_server.models.stop_source_ingestion_request_content import (
        StopSourceIngestionRequestContent,
    )

    try:
        raw: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})
    if not isinstance(raw, dict):
        return api_response(400, {"error": "Request body must be a JSON object"})
    try:
        req = StopSourceIngestionRequestContent.model_validate(raw)
    except ValidationError as exc:
        return api_response(400, {"error": _validation_message(exc)})
    generation_value = req.expected_generation
    if isinstance(generation_value, float) and not generation_value.is_integer():
        return api_response(400, {"error": "expectedGeneration must be a positive integer"})
    generation = int(generation_value)
    run_id = req.expected_run_id
    request_token = req.client_request_token
    request_digest = _stop_request_digest(run_id, generation)
    source_key = {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}
    dao = _get_dao()

    try:
        item = dao.get(source_key, consistent_read=True)
    except ClientError:
        logger.exception("ddb_get_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})
    if not item:
        return api_response(404, {"error": f"Source '{source_id}' not found"})
    if item.get("sourceType") != SourceType.DOCUMENTS:
        return api_response(409, {"error": "Only document source ingestions can be stopped.", "sourceId": source_id})

    prior_token = item.get("stopClientRequestToken")
    if prior_token == request_token and item.get("stopRequestDigest") != request_digest:
        return api_response(
            409,
            {
                "code": "IDEMPOTENCY_TOKEN_REUSED",
                "error": "clientRequestToken was already used for a different stop request.",
                "sourceId": source_id,
            },
            modeled_error_headers(409),
        )

    current_status = item.get("status", "")
    if current_status in (SourceStatus.DELETING, SourceStatus.DELETE_FAILED, SourceStatus.DELETED):
        # Checked before the run: a delete removes currentRunId, so the run
        # comparison would answer RUN_CHANGED for a source that is going away.
        return api_response(
            409,
            {
                "error": f"Source '{source_id}' is being deleted; deletion cannot be stopped.",
                "sourceId": source_id,
                "status": current_status,
            },
        )

    current_run_id = item.get("currentRunId")
    current_generation = int(item.get("ingestionGeneration") or 0)
    if current_run_id != run_id or current_generation != generation:
        return api_response(
            409,
            {
                "code": "RUN_CHANGED",
                "error": "The source is no longer running the ingestion the request names.",
                "sourceId": source_id,
                "currentRunId": current_run_id,
                "currentGeneration": current_generation or None,
            },
            modeled_error_headers(409),
        )

    if current_status in _STOP_CLEANUP_STATUSES:
        return _restart_stop_cleanup(dao, source_key, item, namespace_id, source_id)
    if current_status == SourceStatus.SCAN_STOPPED and item.get("cancellationState") == CANCELLATION_STATE_REQUESTED:
        # The run the request names is the one that was stopped, and its stop has
        # finished. Answer as a replay, whatever the token: a retry of a restart
        # sent with its own token must not turn into a 409. The response is
        # rebuilt rather than echoed, because DynamoDB returns the stored
        # generation as a Decimal and the contract types it as a Long.
        return api_response(202, _stop_response(source_id, run_id, generation))
    if current_status not in _STOPPABLE_INGESTION_STATUSES:
        return api_response(
            409,
            {
                "error": f"Source '{source_id}' has no ingestion to stop (status: '{current_status}').",
                "sourceId": source_id,
                "status": current_status,
            },
        )

    execution_arn = item.get("currentExecutionArn")
    # The token the stop is recorded under. A stop already accepted for this run
    # (REQUESTED) keeps its own token whichever token completes it. The request
    # that recorded it may have failed after the durable write, and the console
    # sends a new token per click, so refusing other tokens would leave the
    # source active for good, with every later write of the run fenced off.
    stop_token = prior_token if prior_token else request_token
    if not prior_token:
        if not execution_arn:
            return api_response(
                409,
                {
                    "code": "EXECUTION_NOT_READY",
                    "error": "The ingestion has not registered its workflow yet; retry this request.",
                    "sourceId": source_id,
                },
                modeled_error_headers(409),
            )
        stoppable_values = {f":stoppable_{i}": status for i, status in enumerate(_STOPPABLE_INGESTION_STATUSES)}
        try:
            dao.update(
                source_key,
                {
                    "cancellationState": CANCELLATION_STATE_REQUESTED,
                    "stopClientRequestToken": request_token,
                    "stopRequestDigest": request_digest,
                    "stopResponse": _stop_response(source_id, run_id, generation),
                    "stopRequestedAt": _now_iso(),
                },
                condition=(
                    f"{RUN_FENCE_CONDITION} AND #status IN ({', '.join(stoppable_values)}) "
                    "AND attribute_not_exists(#stop_token)"
                ),
                condition_values={**run_fence_values(run_id, generation), **stoppable_values},
                condition_names=_STOP_TOKEN_NAMES,
            )
        except ClientError as exc:
            if not _is_condition_failure(exc):
                logger.exception("ddb_stop_request_failed", source_id=source_id)
                return api_response(500, {"error": "Internal server error"})
            latest = dao.get(source_key, consistent_read=True) or {}
            same_run = (
                latest.get("currentRunId") == run_id and int(latest.get("ingestionGeneration") or 0) == generation
            )
            accepted_meanwhile = (
                same_run
                and latest.get("cancellationState") == CANCELLATION_STATE_REQUESTED
                and latest.get("stopClientRequestToken")
            )
            latest_status = latest.get("status")
            if same_run and not accepted_meanwhile and latest_status not in _STOPPABLE_INGESTION_STATUSES:
                # The run ended (for example, it committed) before the stop was recorded.
                return api_response(
                    409,
                    {
                        "error": f"Source '{source_id}' has no ingestion to stop (status: '{latest_status}').",
                        "sourceId": source_id,
                        "status": latest_status,
                    },
                )
            if not accepted_meanwhile:
                emit_metric(_METRIC_NAMESPACE, "FencedWriteRejected", 1, "Count", Writer="StopApi")
                return api_response(
                    409,
                    {
                        "code": "RUN_CHANGED",
                        "error": "The source changed while the stop request was being accepted.",
                        "sourceId": source_id,
                    },
                    modeled_error_headers(409),
                )
            # Another request accepted a stop of the same run first; complete it.
            stop_token = str(latest["stopClientRequestToken"])
            execution_arn = latest.get("currentExecutionArn", execution_arn)

    # From here the stop is durable: every later write of the run fails its fence.
    # The steps below are each safe to repeat, so a 500 is retried with the token.
    # Until a stop of this run gets past them, nothing moves the source on and
    # rescan and delete stay refused, so these two failures are alarmed.
    if not execution_arn:
        logger.error("stop_execution_arn_missing", source_id=source_id, run_id=run_id, generation=generation)
    if not execution_arn or not _stop_exact_execution(execution_arn, source_id, run_id, generation):
        emit_metric(_METRIC_NAMESPACE, "StopFinalizeFailed", 1, "Count")
        return api_response(500, {"error": "Internal server error"})
    stopped = _finalize_stop_status(dao, source_key, source_id, run_id, generation, stop_token)
    if stopped is None:
        emit_metric(_METRIC_NAMESPACE, "StopFinalizeFailed", 1, "Count")
        return api_response(500, {"error": "Internal server error"})
    if stopped.get("status") == SourceStatus.STOPPING and not _start_stop_cleanup(
        namespace_id, source_id, stopped, dao
    ):
        # The source stays STOPPING; any stop of this run restarts the cleanup.
        return api_response(500, {"error": "Internal server error"})

    logger.info(
        "ingestion_stop_accepted", source_id=source_id, namespace_id=namespace_id, run_id=run_id, generation=generation
    )
    return api_response(202, _stop_response(source_id, run_id, generation))


def _restore_document_rescan_failure(
    dao: DynamoDBDAO,
    source_key: dict[str, str],
    source_id: str,
    run_id: str,
    generation: int,
) -> None:
    """Return a claimed document run that was never queued to ``SCAN_FAILED``.

    Fenced on the run it claimed, so it cannot overwrite a later run's status, and
    it removes ``currentRunId`` so that a message SQS accepted despite the error
    cannot start work: the trigger's fenced execution registration then fails and
    stops the execution it started. Best effort: the caller already answers 500.
    """
    try:
        dao.update(
            source_key,
            {"status": SourceStatus.SCAN_FAILED, "errorMessage": "Failed to start ingestion job"},
            remove_fields=["currentRunId", "currentExecutionArn"],
            condition=f"#status = :registered AND {RUN_FENCE_CONDITION}",
            condition_values={":registered": SourceStatus.REGISTERED, **run_fence_values(run_id, generation)},
            condition_names={"#status": "status", **RUN_FENCE_NAMES},
        )
    except ClientError:
        logger.exception("ddb_restore_rescan_failure_failed", source_id=source_id, run_id=run_id)


def _handle_rescan(
    event: dict[str, Any],
    namespace_id: str,
    source_id: str,
    trigger: str = ScanTrigger.MANUAL,
) -> dict[str, Any]:
    """Single entry point for every re-scan trigger (manual, scheduled, event).

    ``trigger`` is recorded on the scan-job row and is always a caller-supplied
    constant, never request data.
    """
    from coa_control_plane_server.models.rescan_source_request_content import RescanSourceRequestContent

    # The body carries only the discard-open-review acknowledgement. It is
    # optional, so an absent body is valid and parses to all-defaults.
    try:
        raw: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})
    try:
        req = RescanSourceRequestContent.model_validate(raw)
    except ValidationError as exc:
        return api_response(400, {"error": _validation_message(exc)})

    try:
        item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("ddb_get_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    if not item:
        return api_response(404, {"error": f"Source '{source_id}' not found"})

    # Snapshot the namespace language for this job before anything is written.
    # A missing namespace or a failed read fails the re-scan; it never falls
    # back to English, and nothing in the request can choose the value.
    try:
        namespace_language = resolve_namespace_language(_get_ns_dao(), namespace_id)
    except NamespaceNotFoundError:
        return api_response(404, {"error": f"Namespace not found: {namespace_id}"})
    except (ClientError, BotoCoreError, LanguageTagError):
        logger.exception("namespace_language_resolve_failed", namespace_id=namespace_id, source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    source_type = item.get("sourceType", "")
    current_status = item.get("status", "")
    now = _now_iso()

    _DB_RESCAN_ALLOWED = (
        SourceStatus.SCAN_FAILED,
        SourceStatus.APPROVED,
        SourceStatus.RESCAN_REVIEW,
    )
    stale_verify = _waits_for_a_lost_verify(item)
    if source_type == SourceType.DATABASE and current_status not in _DB_RESCAN_ALLOWED and not stale_verify:
        return _rescan_status_refusal(source_id, current_status, _DB_RESCAN_ALLOWED)
    # Re-scanning a source with an OPEN re-scan review needs explicit
    # acknowledgement: discovery overwrites the backup blob, dropping every review
    # decision made in the open window. Checked before any write below.
    if (
        source_type == SourceType.DATABASE
        and current_status == SourceStatus.RESCAN_REVIEW
        and not req.confirm_discard_open_review
    ):
        return api_response(
            409,
            {
                "error": (
                    f"Source '{source_id}' has a re-scan review open. Starting a new re-scan discards "
                    f"the review decisions and edits already made in it. Retry with "
                    f"'confirmDiscardOpenReview': true to proceed, or resolve the open review first."
                ),
                "sourceId": source_id,
                "status": current_status,
                # Lets a caller tell this recoverable "confirm and retry" 409
                # apart from the wrong-status 409 above, which retrying cannot fix.
                "confirmationRequired": "confirmDiscardOpenReview",
            },
        )

    # Re-scanning an approved (or drift-reviewed) source is non-destructive:
    # discovery merges onto the live assets. A SCAN_FAILED source takes that path
    # only when what failed was a re-scan.
    scan_origin = _rescan_origin(item) if source_type == SourceType.DATABASE else current_status
    is_rescan = source_type == SourceType.DATABASE and scan_origin in (
        SourceStatus.APPROVED,
        SourceStatus.RESCAN_REVIEW,
    )
    # Whether discovery must rebuild the approved baseline from the backup blob
    # because the live assets are an unreviewed merge.
    had_open_rescan = scan_origin == SourceStatus.RESCAN_REVIEW or (
        current_status == SourceStatus.SCAN_FAILED
        and scan_origin == SourceStatus.APPROVED
        and bool(item.get(BACKUP_SCAN_JOB_FIELD))
    )

    if source_type == SourceType.DOCUMENTS:
        if current_status in SOURCE_ACTIVE_STATUSES:
            return api_response(
                409,
                {
                    "error": (f"Source '{source_id}' is already being ingested (status: '{current_status}')."),
                    "sourceId": source_id,
                    "status": current_status,
                },
            )
        if current_status == SourceStatus.STOP_FAILED:
            return api_response(
                409,
                {
                    "error": (
                        f"Source '{source_id}' could not remove the data of its stopped ingestion. "
                        "Stop the ingestion again to retry the removal, or delete the source."
                    ),
                    "sourceId": source_id,
                    "status": current_status,
                },
            )
        # Allocate the next run with one conditional
        # update in place: a new UUID, generation + 1, cancellation NONE, and the
        # previous run's execution ARN and pipeline fields removed. Writing the
        # item snapshot back instead would drop any field another writer changed
        # after the read above.
        run_id = str(uuid.uuid4())
        previous_generation = item.get("ingestionGeneration")
        generation = int(previous_generation or 0) + 1
        # The condition also pins the generation this request read, so the
        # generation stays monotonic per run: a rescan that read generation N
        # cannot claim N + 1 after a concurrent rescan already ran generation
        # N + 1 to COMPLETED. A source created before run identity has no
        # generation yet and starts at 1.
        if previous_generation is None:
            generation_condition = "attribute_not_exists(#generation)"
            generation_values: dict[str, Any] = {}
        else:
            generation_condition = "#generation = :previous_generation"
            generation_values = {":previous_generation": previous_generation}
        source_key = {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}
        dao = _get_dao()
        try:
            dao.update(
                source_key,
                {
                    "status": SourceStatus.REGISTERED,
                    "currentRunId": run_id,
                    "ingestionGeneration": generation,
                    "cancellationState": CANCELLATION_STATE_NONE,
                    "updatedAt": now,
                },
                remove_fields=[*PIPELINE_RUN_FIELDS, "currentExecutionArn", *_STOP_FIELDS],
                condition=f"#status IN (:completed, :scan_failed, :scan_stopped) AND {generation_condition}",
                condition_values={
                    ":completed": SourceStatus.COMPLETED,
                    ":scan_failed": SourceStatus.SCAN_FAILED,
                    ":scan_stopped": SourceStatus.SCAN_STOPPED,
                    **generation_values,
                },
                condition_names={"#status": "status", "#generation": "ingestionGeneration"},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return api_response(
                    409,
                    {
                        "error": f"Source '{source_id}' is already being ingested.",
                        "sourceId": source_id,
                    },
                )
            logger.exception("ddb_update_failed", source_id=source_id)
            return api_response(500, {"error": "Internal server error"})

        try:
            # A strong read after the claim, so the queued run carries every
            # configuration change committed before it, and only this run's.
            updated_item = dao.get(source_key, consistent_read=True)
            if (
                not updated_item
                or updated_item.get("status") != SourceStatus.REGISTERED
                or updated_item.get("currentRunId") != run_id
                or int(updated_item.get("ingestionGeneration") or 0) != generation
            ):
                raise RuntimeError("claimed document source could not be reloaded")

            tenant_id = updated_item.get("tenantId")
            if not tenant_id:
                raise RuntimeError("claimed document source has no tenantId")

            stored_config = updated_item.get("extractionConfig", {})
            extraction_config = merge_extraction_config(
                ExtractionConfig.model_validate(stored_config) if stored_config else None
            )

            sqs_body: dict[str, Any] = {
                "namespace_id": namespace_id,
                "doc_source_id": source_id,
                "tenant_id": tenant_id,
                "run_id": run_id,
                "ingestion_generation": generation,
                "source_type": updated_item.get("docSourceType", "s3"),
                "s3_prefixes": updated_item.get("s3Prefixes", []),
                "extraction_config": extraction_config,
                "namespace_language": namespace_language,
            }
            if updated_item.get("sourceBucketArn"):
                sqs_body["source_bucket_arn"] = updated_item["sourceBucketArn"]
            if updated_item.get("roleArn"):
                sqs_body["role_arn"] = updated_item["roleArn"]

            # Shape the response before enqueueing: once SQS accepts the message
            # the run is live and must not be rolled back by a later failure.
            response_item = _item_to_detail(updated_item)
            _get_sqs().send_message(
                QueueUrl=_INGESTION_QUEUE_URL,
                MessageBody=json.dumps(sqs_body, default=str),
            )
        except Exception:
            # Any failure after the claim (read, config, serialization, enqueue)
            # must release it, or the source stays REGISTERED with no run behind it.
            logger.exception(
                "document_rescan_enqueue_failed", source_id=source_id, run_id=run_id, generation=generation
            )
            _restore_document_rescan_failure(dao, source_key, source_id, run_id, generation)
            return api_response(500, {"error": "Internal server error"})

        logger.info(
            "document_rescan_started",
            source_id=source_id,
            namespace_id=namespace_id,
            run_id=run_id,
            generation=generation,
        )
        return api_response(200, response_item)

    else:  # DATABASE
        if current_status in SOURCE_ACTIVE_STATUSES and not stale_verify:
            return api_response(
                409,
                {
                    "error": (f"Source '{source_id}' has an active scan (status: '{current_status}')."),
                    "sourceId": source_id,
                    "status": current_status,
                },
            )

        # A graph source has no schema to scan: its "re-scan" re-runs the reachability
        # verify. Branched before any SQL-scan write so it never enters discovery.
        if item.get("sourceSubType") in GRAPH_BACKED_SUB_TYPES:
            return _reverify_graph_source(
                namespace_id,
                source_id,
                current_status,
                trigger,
                now,
                stale_since=item.get("updatedAt") if stale_verify else None,
            )

        # One upstream change emits many Glue events; collapse the burst.
        if trigger == ScanTrigger.EVENT and _within_event_cooldown(item):
            logger.info("event_rescan_debounced", source_id=source_id, last_scan_at=item.get("lastScanAt"))
            return api_response(200, {"sourceId": source_id, "status": current_status, "debounced": True})
        # Take the lock BEFORE writing anything: a conditional update on the status
        # just read decides the winner between concurrent triggers. It also records
        # where this scan started (``_rescan_origin``) and, for a re-scan from
        # APPROVED, drops the stale backup marker.
        #
        # The same write records this run on the row, so an older run that is still
        # retrying can no longer write the source (see ``scan_run``).
        # Microseconds, not seconds: two triggers in the same second would
        # otherwise write the same row.
        scan_job_sk = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        run_id = str(uuid.uuid4())
        try:
            _get_dao().update(
                {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
                {
                    "status": SourceStatus.SCANNING,
                    "currentRunId": run_id,
                    "updatedAt": now,
                    _PRE_SCAN_STATUS_FIELD: scan_origin,
                    CURRENT_SCAN_JOB_FIELD: scan_job_sk,
                },
                remove_fields=[BACKUP_SCAN_JOB_FIELD] if current_status == SourceStatus.APPROVED else None,
                condition="#st = :prev",
                condition_names={"#st": "status"},
                condition_values={":prev": current_status},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                logger.info("rescan_lost_status_race", source_id=source_id, expected=current_status)
                return api_response(
                    409,
                    {
                        "error": f"Source '{source_id}' has an active scan.",
                        "sourceId": source_id,
                        "status": current_status,
                    },
                )
            logger.exception("ddb_update_status_failed", source_id=source_id)
            return api_response(500, {"error": "Internal server error"})

        # The run the row named before this lock, if any.
        prev_run = item.get(CURRENT_SCAN_JOB_FIELD)

        def _release_lock() -> None:
            """Hand the source back, so a failure here does not strand it in SCANNING.

            Also puts back the run the row named before, or removes the field if it
            had none: this run never started, so leaving it recorded would fence out
            an older run that is still being retried. Only undoes this run's own claim.
            """
            fields: dict[str, Any] = {"status": current_status, "updatedAt": _now_iso()}
            if prev_run:
                fields[CURRENT_SCAN_JOB_FIELD] = prev_run
            _get_dao().update(
                {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
                fields,
                remove_fields=None if prev_run else [CURRENT_SCAN_JOB_FIELD],
                condition="attribute_exists(PK) AND #run = :this_run",
                condition_names={"#run": CURRENT_SCAN_JOB_FIELD},
                condition_values={":this_run": scan_job_sk},
                raise_on_error=False,
            )

        try:
            _get_scan_dao().put(
                {
                    "PK": f"SRC#{source_id}",
                    "SK": scan_job_sk,
                    "sourceId": source_id,
                    "namespaceId": namespace_id,
                    "namespaceLanguage": namespace_language,
                    "status": "IN_PROGRESS",
                    "scanType": "full",
                    "triggerType": trigger,
                    "startedAt": now,
                    "createdAt": now,
                }
            )
        except ClientError:
            logger.exception("ddb_put_scan_job_failed", source_id=source_id)
            _release_lock()
            return api_response(500, {"error": "Internal server error"})

        try:
            _get_sqs().send_message(
                QueueUrl=_SCAN_QUEUE_URL,
                MessageBody=json.dumps(
                    {
                        # The trigger derives the bare sourceId from this for the
                        # execution input, where the state machine's SCAN_FAILED step
                        # and the reaper key the sources row on it.
                        "datasourceId": f"DS#{source_id}",
                        "runId": run_id,
                        "scanJobId": f"SCAN#{uuid.uuid4()}",
                        "scanJobPK": f"SRC#{source_id}",
                        "scanJobSK": scan_job_sk,
                        "namespaceId": namespace_id,
                        "namespaceLanguage": namespace_language,
                        "scanType": "full",
                        "isRescan": is_rescan,
                        "hadOpenRescan": had_open_rescan,
                    }
                ),
            )
        except ClientError:
            logger.exception("sqs_send_failed", source_id=source_id)
            # Nothing will ever run this scan, and no state machine started, so the
            # reaper cannot help either. Without this the source sits in SCANNING
            # and every retry is refused as an active scan.
            _release_lock()
            # "FAILED" is the scan-JOB vocabulary (what the state machine writes and
            # what the console renders as a failure). SCAN_FAILED is the source row's.
            _get_scan_dao().update(
                {"PK": f"SRC#{source_id}", "SK": scan_job_sk},
                {"status": "FAILED", "errorMessage": "Could not enqueue the scan"},
                condition="attribute_exists(PK)",
                raise_on_error=False,
            )
            return api_response(500, {"error": "Internal server error"})

        return api_response(202, {"sourceId": source_id, "scanJobId": scan_job_sk, "status": "IN_PROGRESS"})


# Longer than any verify can take: the queue redrives a message 3 times, 90 s apart,
# and each attempt is capped by the Lambda's 30 s timeout.
_GRAPH_VERIFY_STALE_AFTER = timedelta(minutes=15)


def _waits_for_a_lost_verify(item: dict[str, Any]) -> bool:
    """A graph source still REGISTERED long after any verify could have finished: its verify was lost.

    It can then be re-verified.
    """
    if item.get("sourceSubType") not in GRAPH_BACKED_SUB_TYPES or item.get("status") != SourceStatus.REGISTERED:
        return False
    raw = str(item.get("updatedAt", ""))
    try:
        updated = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        logger.warning("graph_verify_stale_check_unreadable_updated_at", source_id=item.get("sourceId"), updated_at=raw)
        return False
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    return datetime.now(UTC) - updated > _GRAPH_VERIFY_STALE_AFTER


def _rescan_status_refusal(source_id: str, current_status: str, allowed: tuple[str, ...]) -> dict[str, Any]:
    """The 409 for a database re-scan from a status it is not allowed from."""
    return api_response(
        409,
        {
            "error": (
                f"Re-scan is only allowed when status is one of {', '.join(allowed)} (current: '{current_status}')."
            ),
            "sourceId": source_id,
            "status": current_status,
        },
    )


@dataclass(frozen=True)
class GraphPolicyUpdate:
    """An already validated policy edit and the source snapshot it replaces."""

    previous: dict[str, Any]
    fields: dict[str, Any]


def _reverify_graph_source(
    namespace_id: str,
    source_id: str,
    current_status: str,
    trigger: str,
    now: str,
    stale_since: str | None = None,
    *,
    policy_update: GraphPolicyUpdate | None = None,
) -> dict[str, Any]:
    """Re-run the reachability verify of an RDF_SPARQL source.

    Takes the same conditional status lock the SQL re-scan takes (the status just
    read → ``REGISTERED``, an active status), so two triggers cannot both enqueue.
    A source left ``REGISTERED`` (``stale_since``, its ``updatedAt``) is already in that
    status, so the lock also requires the ``updatedAt`` just read; releasing it restores
    that value, so a failed enqueue doesn't restart the 15-minute wait.
    An unchanged configuration keeps serving during re-verification. A policy edit
    writes its metadata atomically with the lock and pauses queries until approved;
    failed enqueueing restores the previous snapshot only while that lock is still ours.
    """
    if policy_update is not None and not _GRAPH_VERIFY_QUEUE_URL:
        logger.error("graph_verify_queue_not_configured", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})
    condition = "#st = :prev"
    condition_names = {"#st": "status"}
    condition_values = {":prev": current_status}
    fields: dict[str, Any] = {"status": SourceStatus.REGISTERED, "updatedAt": now}
    if policy_update is not None:
        fields.update(policy_update.fields)
        fields["queryable"] = False
        condition += " AND #cfg = :previousConfig"
        condition_names["#cfg"] = "configuration"
        condition_values[":previousConfig"] = policy_update.previous["configuration"]
        condition_names["#ua"] = "updatedAt"
        if "updatedAt" in policy_update.previous:
            condition += " AND #ua = :previousUpdatedAt"
            condition_values[":previousUpdatedAt"] = policy_update.previous["updatedAt"]
        else:
            condition += " AND attribute_not_exists(#ua)"
    if stale_since is not None:
        condition += " AND #ua = :prevUpdatedAt"
        condition_names["#ua"] = "updatedAt"
        condition_values[":prevUpdatedAt"] = stale_since
    try:
        _get_dao().update(
            {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
            fields,
            condition=condition,
            condition_names=condition_names,
            condition_values=condition_values,
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            logger.info("graph_reverify_lost_status_race", source_id=source_id, expected=current_status)
            return api_response(
                409,
                {
                    "error": f"Source '{source_id}' is already being verified.",
                    "sourceId": source_id,
                    "status": current_status,
                },
            )
        logger.exception("ddb_update_status_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    def _release_lock() -> None:
        if policy_update is not None:
            # Do not roll back a completed verification, deletion or intervening edit.
            names = {f"#locked{i}": field for i, field in enumerate(fields)}
            values = {f":locked{i}": value for i, value in enumerate(fields.values())}
            restore = {field: policy_update.previous[field] for field in fields if field in policy_update.previous}
            _get_dao().update(
                {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
                restore,
                remove_fields=[field for field in fields if field not in policy_update.previous],
                condition=" AND ".join(f"#locked{i} = :locked{i}" for i in range(len(fields))),
                condition_names=names,
                condition_values=values,
                auto_timestamp=False,
                raise_on_error=False,
            )
            return
        _get_dao().update(
            {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
            {"status": current_status, "updatedAt": stale_since or _now_iso()},
            condition="attribute_exists(PK)",
            raise_on_error=False,
        )

    scan_job_sk = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    try:
        _get_scan_dao().put(
            {
                "PK": f"SRC#{source_id}",
                "SK": scan_job_sk,
                "sourceId": source_id,
                "namespaceId": namespace_id,
                "status": "IN_PROGRESS",
                "scanType": REACHABILITY_SCAN_TYPE,
                "triggerType": trigger,
                "startedAt": now,
                "createdAt": now,
            }
        )
    except ClientError:
        logger.exception("ddb_put_scan_job_failed", source_id=source_id)
        _release_lock()
        return api_response(500, {"error": "Internal server error"})

    try:
        _get_sqs().send_message(
            QueueUrl=_GRAPH_VERIFY_QUEUE_URL,
            MessageBody=verify_message(source_id, namespace_id, scan_job_sk),
        )
    except (ClientError, BotoCoreError):
        logger.exception("graph_verify_enqueue_failed", source_id=source_id)
        _release_lock()
        _get_scan_dao().update(
            {"PK": f"SRC#{source_id}", "SK": scan_job_sk},
            {"status": "FAILED", "errorMessage": "Could not enqueue the reachability check"},
            condition="attribute_exists(PK)",
            raise_on_error=False,
        )
        return api_response(500, {"error": "Internal server error"})

    return api_response(202, {"sourceId": source_id, "scanJobId": scan_job_sk, "status": "IN_PROGRESS"})


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point for the Sources API.

    Dispatches the API Gateway proxy request to the matching source-registry
    route and returns the proxy response. Any unhandled exception is logged and
    converted to a 500 so the API never leaks an internal error to the caller.
    """
    # EventBridge Scheduler invokes this same Lambda with a synthetic payload
    # (not an API Gateway event) to fire a recurring rescan. Deliberately outside
    # the catch-all below: Scheduler reads any returned value as success, so the
    # 500-shaped dict would hide a broken schedule that keeps ticking forever.
    if event.get("scheduledRescan"):
        return _handle_scheduled_rescan(event)

    try:
        return _route(event, context)
    except Exception:
        logger.exception("unhandled_error")
        return api_response(500, {"error": "Internal server error"})


# Source-row attribute holding each automated trigger's on/off switch. MANUAL is
# absent on purpose: a steward can always re-scan through the API.
_AUTOMATED_RESCAN_SWITCH: dict[str, str] = {
    ScanTrigger.SCHEDULED: "rescanSchedule",
    ScanTrigger.EVENT: "eventRescan",
}
# Skip reasons whose trigger outlived its source: the delete has run, or is
# running, its trigger teardown, so the caller removes the trigger it came from.
_TRIGGER_OUTLIVED_SOURCE = frozenset({"source_not_found", "source_being_deleted"})


def _automated_rescan_skip_reason(namespace_id: str, source_id: str, trigger: str) -> str | None:
    """Why an automated re-scan must not start, or None when it may.

    Reads the source row and checks the switch for ``trigger``. Turning a
    trigger off deletes its schedule or rule, but a delivery already in flight,
    a schedule or rule that survived a failed delete, or a direct invocation
    still reaches the consumers, so the record is the authority. Kept out of
    ``_handle_rescan`` so a manual re-scan works with automation off.

    Raises:
        ClientError: when the source row cannot be read, including a missing
            table, which must not read as a deleted source; the caller decides
            whether that is retried.
    """
    switch = _AUTOMATED_RESCAN_SWITCH.get(trigger)
    if switch is None:
        return "not_an_automated_trigger"
    # Consistent: a source written a moment ago must not read as missing, or the
    # caller would delete its trigger.
    item = _get_dao().get(
        {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}, consistent_read=True, raise_on_missing_table=True
    )
    if not item:
        return "source_not_found"
    if item.get("status") in _DYING_STATUSES:
        return "source_being_deleted"
    if item.get("sourceType") != SourceType.DATABASE:
        return "not_a_database_source"
    config = item.get(switch)
    if not isinstance(config, dict) or not config.get("enabled"):
        return f"{switch}_disabled"
    return None


def _handle_scheduled_rescan(event: dict[str, Any]) -> dict[str, Any]:
    """Handle an EventBridge Scheduler invocation: fire a SCHEDULED rescan.

    The schedule payload carries the namespace and source ids. This reuses the
    same rescan path as the API (bookkeeping, status transition, enqueue) with
    the trigger stamped SCHEDULED. A rejected rescan (e.g. an active scan) is
    logged and swallowed — the next scheduled tick will retry. A tick for a
    source whose ``rescanSchedule`` is not enabled, or that is not a database
    source, is skipped the same way without starting a scan.

    Raises:
        ValueError: when the payload carries no ids, which means the schedule
            itself is malformed rather than the rescan being declined. Raising
            is what marks the invocation failed so Scheduler's retry policy and
            DLQ see it; returning would let a dead schedule tick indefinitely.
    """
    namespace_id = event.get("namespaceId", "")
    source_id = event.get("sourceId", "")
    if not namespace_id or not source_id:
        logger.error("scheduled_rescan_missing_ids", event_keys=sorted(event.keys()))
        raise ValueError("scheduled rescan payload requires namespaceId and sourceId")

    try:
        skip_reason = _automated_rescan_skip_reason(namespace_id, source_id, ScanTrigger.SCHEDULED)
    except ClientError:
        logger.exception("ddb_get_failed", source_id=source_id)
        return {"ok": False, "statusCode": 500}
    if skip_reason in _TRIGGER_OUTLIVED_SOURCE and not _delete_rescan_schedule(source_id):
        # The schedule outlived its source and ticks until something removes it.
        logger.error("rescan_trigger_reap_failed", namespace_id=namespace_id, source_id=source_id, trigger="schedule")
    if skip_reason:
        # Returned, not raised: a schedule that outlived its OFF switch would
        # otherwise run Scheduler's full retry policy on every tick. The warning
        # is what makes such a schedule visible.
        logger.warning(
            "scheduled_rescan_skipped",
            namespace_id=namespace_id,
            source_id=source_id,
            reason=skip_reason,
        )
        return {"ok": False, "skipped": skip_reason}

    logger.info("scheduled_rescan_triggered", namespace_id=namespace_id, source_id=source_id)
    # Empty event so confirmDiscardOpenReview stays false: a scheduled tick must
    # not discard a steward's open review.
    response = _handle_rescan({}, namespace_id, source_id, trigger=ScanTrigger.SCHEDULED)
    status_code = response.get("statusCode")
    if status_code not in (200, 202):
        logger.warning(
            "scheduled_rescan_not_started",
            namespace_id=namespace_id,
            source_id=source_id,
            status_code=status_code,
        )
    return {"ok": status_code in (200, 202), "statusCode": status_code}


_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


def _body_bound_error(event: dict[str, Any], http_method: str, resource: str) -> str | None:
    """Shape or upper-bound violation in the JSON body, or None (unparseable bodies are the handler's to report).

    Every request body in the contract is a JSON object. A body that parses to
    anything else (``null``, a list, a string, a number) is rejected here, once,
    rather than reaching a handler that calls ``.get`` on it and fails as a 500.
    """
    raw = event.get("body")
    if not raw or not isinstance(raw, str):
        return None
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if http_method in _BODY_METHODS and not isinstance(body, dict):
        return "Request body must be a JSON object"
    return body_bound_error(http_method, resource, body)


def _route(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    http_method: str = event.get("httpMethod", "")
    resource: str = event.get("resource", "")
    # API Gateway passes pathParameters percent-encoded (Smithy clients encode every
    # httpLabel per RFC 3986), so decode once here for every route below.
    path_params: dict[str, str] = {
        key: unquote(value) for key, value in (event.get("pathParameters") or {}).items() if value is not None
    }
    namespace_id: str = path_params.get("namespaceId", "")

    logger.info("request_received", method=http_method, resource=resource, namespace_id=namespace_id)

    if not namespace_id:
        return api_response(400, {"error": "namespaceId is required"})
    try:
        validate_namespace_id(namespace_id, "namespaceId")
    except ValueError as exc:
        return api_response(400, {"error": str(exc)})

    # Validate the sourceId once for every {sourceId} route: it feeds DDB keys,
    # a DataZone search prefix, a catalog name and an STS session name.
    if path_params.get("sourceId"):
        try:
            validate_source_id(path_params["sourceId"], "sourceId")
        except ValueError as exc:
            return api_response(400, {"error": str(exc)})

    # Declared bounds the handlers below do not check themselves: path-label
    # lengths and the upper bounds of each body's members (see .contract).
    bound_error = label_bound_error(http_method, resource, path_params) or _body_bound_error(
        event, http_method, resource
    )
    if bound_error:
        return api_response(400, {"error": bound_error})

    if resource == "/namespaces/{namespaceId}/sources":
        if http_method == "GET":
            return _handle_list(event, namespace_id)
        if http_method == "POST":
            # Retry-safe with a body ``clientToken``: a retried database create
            # would otherwise register a duplicate source and enqueue a second scan.
            return idempotent_create(
                event,
                lambda ev: _handle_create(ev, namespace_id),
                operation="CreateSource",
                error_field="error",
            )

    if resource == "/namespaces/{namespaceId}/sources/upload-urls" and http_method == "POST":
        return _handle_upload_urls(event, namespace_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}":
        source_id: str = path_params.get("sourceId", "")
        if not source_id:
            return api_response(400, {"error": "sourceId is required"})
        if http_method == "GET":
            return _handle_get(namespace_id, source_id)
        if http_method == "DELETE":
            return _handle_delete(namespace_id, source_id, context)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/rescan" and http_method == "POST":
        source_id = path_params.get("sourceId", "")
        if not source_id:
            return api_response(400, {"error": "sourceId is required"})
        # Retry-safe with a body ``clientToken``: a retried rescan would otherwise
        # get 409 (active scan) instead of its original 202.
        return idempotent_create(
            event,
            lambda ev: _handle_rescan(ev, namespace_id, source_id),
            operation="RescanSource",
            error_field="error",
        )

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/stop" and http_method == "POST":
        source_id = path_params.get("sourceId", "")
        if not source_id:
            return api_response(400, {"error": "sourceId is required"})
        return _handle_stop_ingestion(event, namespace_id, source_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/approve" and http_method == "POST":
        source_id = path_params.get("sourceId", "")
        if not source_id:
            return api_response(400, {"error": "sourceId is required"})
        return _handle_approve_source(event, namespace_id, source_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/reject" and http_method == "POST":
        source_id = path_params.get("sourceId", "")
        if not source_id:
            return api_response(400, {"error": "sourceId is required"})
        return _handle_reject_source(event, namespace_id, source_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/tables" and http_method == "GET":
        source_id = path_params.get("sourceId", "")
        if not source_id:
            return api_response(400, {"error": "sourceId is required"})
        return _handle_list_tables(event, namespace_id, source_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}" and http_method == "GET":
        source_id = path_params.get("sourceId", "")
        table_id = path_params.get("tableId", "")
        if not source_id or not table_id:
            return api_response(400, {"error": "sourceId and tableId are required"})
        return _handle_get_table(namespace_id, source_id, table_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/review" and http_method == "PUT":
        source_id = path_params.get("sourceId", "")
        table_id = path_params.get("tableId", "")
        if not source_id or not table_id:
            return api_response(400, {"error": "sourceId and tableId are required"})
        return _handle_review_table(event, namespace_id, source_id, table_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keep" and http_method == "PUT":
        source_id = path_params.get("sourceId", "")
        table_id = path_params.get("tableId", "")
        if not source_id or not table_id:
            return api_response(400, {"error": "sourceId and tableId are required"})
        return _handle_keep_rescan_removal(event, namespace_id, source_id, table_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/metadata" and http_method == "PATCH":
        source_id = path_params.get("sourceId", "")
        table_id = path_params.get("tableId", "")
        if not source_id or not table_id:
            return api_response(400, {"error": "sourceId and tableId are required"})
        return _handle_update_table_metadata(event, namespace_id, source_id, table_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keys" and http_method == "PATCH":
        source_id = path_params.get("sourceId", "")
        table_id = path_params.get("tableId", "")
        if not source_id or not table_id:
            return api_response(400, {"error": "sourceId and tableId are required"})
        return _handle_update_table_keys(event, namespace_id, source_id, table_id)

    if (
        resource == "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/review"
        and http_method == "PUT"
    ):
        source_id = path_params.get("sourceId", "")
        table_id = path_params.get("tableId", "")
        column_name = path_params.get("columnName", "")
        if not source_id or not table_id or not column_name:
            return api_response(400, {"error": "sourceId, tableId, and columnName are required"})
        return _handle_review_column(event, namespace_id, source_id, table_id, column_name)

    if (
        resource == "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/metadata"
        and http_method == "PATCH"
    ):
        source_id = path_params.get("sourceId", "")
        table_id = path_params.get("tableId", "")
        column_name = path_params.get("columnName", "")
        if not source_id or not table_id or not column_name:
            return api_response(400, {"error": "sourceId, tableId, and columnName are required"})
        return _handle_update_column_metadata(event, namespace_id, source_id, table_id, column_name)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/scan" and http_method == "GET":
        source_id = path_params.get("sourceId", "")
        if not source_id:
            return api_response(400, {"error": "sourceId is required"})
        return _handle_list_scan_jobs(event, namespace_id, source_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}" and http_method == "GET":
        source_id = path_params.get("sourceId", "")
        job_id = path_params.get("jobId", "")
        if not source_id or not job_id:
            return api_response(400, {"error": "sourceId and jobId are required"})
        return _handle_get_scan_job(namespace_id, source_id, job_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/rescan-schedule" and http_method == "PUT":
        source_id = path_params.get("sourceId", "")
        if not source_id:
            return api_response(400, {"error": "sourceId is required"})
        return _handle_put_rescan_schedule(event, namespace_id, source_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/event-rescan" and http_method == "PUT":
        source_id = path_params.get("sourceId", "")
        if not source_id:
            return api_response(400, {"error": "sourceId is required"})
        return _handle_put_event_rescan(event, namespace_id, source_id)

    if resource == "/namespaces/{namespaceId}/sources/{sourceId}/metadata" and http_method == "PUT":
        source_id = path_params.get("sourceId", "")
        if not source_id:
            return api_response(400, {"error": "sourceId is required"})
        return _handle_update_metadata(event, namespace_id, source_id)

    return api_response(404, {"error": f"Unknown route: {http_method} {resource}"})
