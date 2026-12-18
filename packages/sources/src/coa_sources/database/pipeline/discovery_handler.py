# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discovery step handler — invoked by the scan pipeline state machine.

Reads the data source configuration from DynamoDB, dispatches to the
appropriate connector, discovers metadata, and persists to DataZone.

Input (from Step Functions):
    {
        "datasourceId": "DS#<id>",
        "scanJobId": "SCAN#<jobId>",
        "namespaceId": "<namespace-id>",
        "scanType": "full" | "incremental",
        "isRescan": true   # optional; set only for a re-scan of an already-
                           # approved source (or a retry of one that failed).
                           # When true, discovery MERGES onto
                           # the live assets (preserving curated metadata)
                           # instead of overwriting them. Absent/false on a
                           # first scan.
        "hadOpenRescan": true  # optional; true only when the live assets are an
                           # un-approved merge: the source was already in
                           # RESCAN_REVIEW (a prior re-scan still open), or this
                           # retries a failed re-scan that had written its
                           # backup. Only then is the S3 backup blob the
                           # approved pre-image to reconstruct the diff baseline
                           # from. When re-scanning from APPROVED (false/absent),
                           # the live assets ARE the approved baseline and any
                           # leftover backup blob is stale and must be ignored.
    }
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError
from coa_common.constants import datasource_external_id
from coa_common.dao import DynamoDBDAO
from coa_common.domain_models import DiscoveredMetadata, ReviewStatus
from coa_common.metadata_store.reader import read_assets_for_datasource
from coa_common.s3 import get_s3_client, read_file_bytes, upload_json
from coa_control_plane_server.models.source_status import SourceStatus
from coa_control_plane_server.models.source_sub_type import SourceSubType

from coa_sources.client_errors import CLIENT_SAFE_FLAG, client_safe_error, is_client_safe
from coa_sources.database.connector_binding import ConnectorBindingError, require_connector_namespace_binding
from coa_sources.database.connectors import (
    MetadataConnector,
    get_connector,
)
from coa_sources.database.connectors.glue_connection_provisioner import native_grant_target_error
from coa_sources.database.errors import PermanentScanError, TransientScanError, is_permanent_scan_error
from coa_sources.database.glue_ownership import assert_namespace_may_catalog
from coa_sources.database.metadata_writer import write_to_datazone
from coa_sources.database.metrics import emit_metric
from coa_sources.database.progress import remaining_s, set_remaining_time_source
from coa_sources.database.rescan import (
    diff_tables,
    mark_for_enrichment_backfill,
    merged_write_set,
    needs_enrichment_backfill,
    reconstruct_approved_baseline,
)
from coa_sources.database.rescan_backup import BACKUP_SCAN_JOB_FIELD, backup_s3_key, build_rescan_backup
from coa_sources.database.scan_run import scan_run_fence
from coa_sources.database.secret_binding import SecretNamespaceBindingError, require_secret_namespace_binding
from coa_sources.database.sub_types import CONNECTOR_BACKED_SUB_TYPES

logger = logging.getLogger(__name__)
# The level is set on the package logger too, not only on this module's: the
# connectors, the Athena sampler and the DataZone writer log from their own
# modules, which otherwise inherit the Lambda root logger's WARNING and drop
# every INFO line, so a scan that hit the 900 s timeout left no trace of which
# phase used the time. Third-party loggers (boto3, urllib3) keep the root level.
# A Lambda advanced-logging level (AWS_LAMBDA_LOG_LEVEL) wins over LOG_LEVEL; Python
# has no TRACE, so it maps to DEBUG as the Lambda runtime does.
_LOG_LEVEL = os.getenv("AWS_LAMBDA_LOG_LEVEL") or os.getenv("LOG_LEVEL") or "INFO"
_LOG_LEVEL = "DEBUG" if _LOG_LEVEL == "TRACE" else _LOG_LEVEL
logger.setLevel(_LOG_LEVEL)
logging.getLogger("coa_sources").setLevel(_LOG_LEVEL)

DATASOURCES_TABLE = os.environ["SOURCES_TABLE"]
SCAN_JOBS_TABLE = os.environ["SOURCE_SCAN_JOBS_TABLE"]
SMUS_DOMAIN_ID = os.environ["SMUS_DOMAIN_ID"]
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
# S3 bucket for the re-scan backup blob (pre-rescan asset forms + change-set),
# read back by the approve/reject worker. Present on both first-scan and re-scan
# invocations of this Lambda; only the re-scan path uses it.
BUCKET_NAME = os.environ.get("BUCKET_NAME", "")

# Guardrail: maximum number of tables a single source may register as DataZone
# assets in one discovery pass. Above this, the scan fails fast with an
# actionable message rather than silently hitting the Lambda timeout. 0 (or
# unset) disables the cap. Discovery itself is cheap; the cost is the per-table
# DataZone asset write, so the cap is sized to what the parallel writer clears
# well within the 15-minute Lambda timeout.
try:
    MAX_TABLES_PER_SOURCE = int(os.environ.get("MAX_TABLES_PER_SOURCE", "0"))
except ValueError:
    logger.warning(
        "Invalid MAX_TABLES_PER_SOURCE=%r; expected an integer. Disabling the table cap (0).",
        os.environ.get("MAX_TABLES_PER_SOURCE"),
    )
    MAX_TABLES_PER_SOURCE = 0

# Cap on the failed-table names stored on the scan-job record. A DynamoDB item is
# limited to 400 KB and this list is a signal, not an inventory — the count next
# to it is always exact.
_MAX_REPORTED_FAILED_TABLES = 50

_ds_dao: DynamoDBDAO | None = None
_scan_dao: DynamoDBDAO | None = None
_ns_dao: DynamoDBDAO | None = None


def _get_ds_dao() -> DynamoDBDAO:
    global _ds_dao
    if _ds_dao is None:
        _ds_dao = DynamoDBDAO(DATASOURCES_TABLE, region=AWS_REGION)
    return _ds_dao


def _get_scan_dao() -> DynamoDBDAO:
    global _scan_dao
    if _scan_dao is None:
        _scan_dao = DynamoDBDAO(SCAN_JOBS_TABLE, region=AWS_REGION)
    return _scan_dao


def _get_ns_dao() -> DynamoDBDAO:
    global _ns_dao
    if _ns_dao is None:
        table_name = os.environ.get("NAMESPACES_TABLE", "")
        if not table_name:
            raise RuntimeError("NAMESPACES_TABLE environment variable not set")
        _ns_dao = DynamoDBDAO(table_name, region=AWS_REGION)
    return _ns_dao


def _read_existing_backup(source_id: str) -> dict[str, Any] | None:
    """Read the current re-scan backup blob (the last-approved pre-image), or None.

    Called ONLY when the source was in RESCAN_REVIEW at re-scan time (a prior
    re-scan is still open), so the live assets are an interim, un-approved state
    and this blob is the approved pre-image to diff against (see
    ``rescan.reconstruct_approved_baseline``). The caller gates on that condition,
    NOT on blob presence: a blob can also be left behind on an APPROVED source
    and such a stale blob must never drive the baseline. A missing/unreadable blob or
    any read error returns None. Best-effort by design: it must not fail the scan.
    """
    if not BUCKET_NAME:
        return None
    try:
        raw = read_file_bytes(get_s3_client(), BUCKET_NAME, backup_s3_key(source_id))
        return json.loads(raw)
    except Exception:
        logger.info(
            "No readable re-scan backup for %s; treating live assets as the approved baseline",
            source_id,
        )
        return None


def _delete_existing_backup(source_id: str) -> None:
    """Delete the re-scan backup blob a no-drift re-scan rebuilt its baseline from.

    Best-effort, like the worker's delete on approve/reject: a missing key is a
    no-op and any error is logged, not raised. A blob left behind is harmless to
    the next re-scan from APPROVED, which ignores it.
    """
    if not BUCKET_NAME:
        return
    try:
        get_s3_client().delete_object(Bucket=BUCKET_NAME, Key=backup_s3_key(source_id))
    except Exception:
        logger.warning("Could not delete the stale re-scan backup for %s", source_id)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point for the Discovery step."""
    datasource_id = event["datasourceId"]  # "DS#<uuid>"
    scan_job_id = event["scanJobId"]
    namespace_id = event["namespaceId"]
    scan_type = event.get("scanType", "full")
    scan_job_sk = event.get("scanJobSK", scan_job_id)  # ISO timestamp SK for source-scan-jobs
    # Re-scan of an already-approved source (set by the rescan trigger; "false"
    # on a first scan). Drives the merge-onto-live-assets path below. The trigger
    # normalizes this to a string, so parse it as one (a bare bool works too).
    is_rescan = str(event.get("isRescan", "")).strip().lower() == "true"
    # Parsed as a string like isRescan (see the module docstring).
    had_open_rescan = str(event.get("hadOpenRescan", "")).strip().lower() == "true"

    source_id = datasource_id.removeprefix("DS#")

    # Progress lines in the long phases report the invocation's remaining time.
    get_remaining = getattr(context, "get_remaining_time_in_millis", None)
    set_remaining_time_source(get_remaining if callable(get_remaining) else None)

    logger.info(
        "Discovery started: datasource=%s scan_job=%s type=%s",
        datasource_id,
        scan_job_id,
        scan_type,
    )

    # sources-table key schema: PK=NS#{namespaceId}, SK=SRC#{sourceId}
    source_key = {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}
    # source-scan-jobs key schema: PK=SRC#{sourceId}, SK=<ISO timestamp>
    scan_job_key = {"PK": f"SRC#{source_id}", "SK": scan_job_sk}

    try:
        item = _get_ds_dao().get(source_key)
        if not item:
            raise ValueError(f"Data source not found: {datasource_id}")

        # A Step Functions retry of this same run (discovery retries a transient
        # failure within one execution, with the same input): an earlier attempt
        # already wrote the backup and may have started the merge, so the live
        # assets can be partly merged. The marker names the run that wrote the
        # backup, so rebuild the baseline from the backup when it names this one.
        if is_rescan and item.get(BACKUP_SCAN_JOB_FIELD) == scan_job_sk:
            had_open_rescan = True

        # Mark source as SCANNING while the row exists and no newer run has taken it.
        # A retry of a replaced run stops here (ValueError: permanent, not retried):
        # going on would scan next to the newer run, or put a finished source back in
        # SCANNING where nothing would move it on.
        try:
            _get_ds_dao().update(
                key=source_key,
                update_fields={"status": SourceStatus.SCANNING},
                **scan_run_fence(scan_job_sk),
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            raise ValueError(f"Data source {datasource_id} was deleted, or a newer scan of it has started.") from exc

        source_type = item["sourceSubType"]
        raw_config = item.get("configuration", "{}")
        config = json.loads(raw_config) if isinstance(raw_config, str) else raw_config

        # Re-verify the secret still lists this namespace before anything reads it:
        # registration checks the caller's ARN, not the stored one, and the shared
        # role's IAM conditions can only assert the tag exists. A refusal raises and
        # the scan fails. Skipped for DATABRICKS_SQL_WAREHOUSE, whose secret is read
        # by the connector as the customer's role, never by this role.
        if source_type != SourceSubType.DATABRICKS_SQL_WAREHOUSE:
            require_secret_namespace_binding(config.get("credentialSecretArn"), namespace_id, datasource_id)

        # Dispatch to the appropriate connector. All JDBC engines (incl. Snowflake)
        # are discovered directly via their driver dialect (see connectors/dialects.py).
        connector = get_connector(source_type)
        scan_start = time.monotonic()
        metadata = _discover(connector, config, datasource_id, namespace_id, source_type, item)

        if MAX_TABLES_PER_SOURCE and len(metadata.tables) > MAX_TABLES_PER_SOURCE:
            raise ValueError(
                f"Source has {len(metadata.tables)} tables, exceeding the limit of "
                f"{MAX_TABLES_PER_SOURCE}. Narrow the scope with schemaFilter / "
                f"schemaExcludeFilter / tableFilter on the source configuration "
                f"(e.g. exclude system schemas), then re-scan."
            )

        # Persist discovered metadata to DataZone.
        project_id = _get_project_id(namespace_id)
        write_metadata = metadata
        rescan_tables_approved = 0
        # Whether this re-scan leaves anything for the steward to review. A
        # re-scan that finds nothing (no drift and no carried-forward orphaned
        # tables) returns straight to APPROVED instead of parking in
        # RESCAN_REVIEW; enrichment reads this via the reviewNeeded return field.
        # Default True so a first scan (which ignores it) and any unset path stay
        # on the review side; set for real inside the re-scan branch below.
        rescan_review_needed = True
        # The backup the baseline was rebuilt from, when there was one (re-scan only).
        existing_backup: dict[str, Any] | None = None
        if is_rescan:
            # Re-scan of an already-approved source: MERGE onto the live assets
            # instead of blindly overwriting them. Curated metadata (steward
            # edits, approved AI) is preserved; only changed items reset to
            # PENDING_REVIEW. Unchanged tables are skipped and removed tables
            # are left in place (deleted only when the steward approves). The one
            # exception: an approved table with no metadata at all goes back
            # through enrichment (see backfill_ids below).
            #
            # The baseline for the diff / merge / backup must be the last
            # APPROVED state, not the last scan. If a prior re-scan is still open
            # in RESCAN_REVIEW (had_open_rescan), the live assets are that interim,
            # un-approved merge; the existing backup blob holds the approved
            # pre-image, so we reconstruct the approved baseline from (live, backup)
            # and read the backup BEFORE the merge below overwrites it. Interim
            # un-approved edits made during an open review are intentionally NOT
            # preserved across a fresh re-scan.
            existing_backup = _read_existing_backup(source_id) if had_open_rescan else None
            logger.info("Re-scan asset read starting: datasource=%s remaining_s=%s", datasource_id, remaining_s())
            live = read_assets_for_datasource(SMUS_DOMAIN_ID, project_id, datasource_id)
            accepted = reconstruct_approved_baseline(live, existing_backup, source_id=source_id)
            diff = diff_tables(accepted, metadata.tables)
            logger.info(
                "Re-scan diff for %s: added=%d removed=%d modified=%d unchanged=%d",
                datasource_id,
                len(diff.added),
                len(diff.removed),
                len(diff.modified),
                len(diff.unchanged),
            )
            write_tables = merged_write_set(diff, accepted, metadata.tables)
            accepted_by_id = {t.table_id: t for t in accepted}
            # Tables an earlier run merged that now diff as unchanged (for example the
            # upstream change was reverted before this run): merged_write_set skips
            # unchanged tables, so their live asset would keep that run's merge. Put
            # the approved version from the backup back. They are unchanged, so they
            # count as approved below and do not make anything to review.
            restore_ids: list[str] = []
            if existing_backup:
                unchanged_set = set(diff.unchanged)
                restore_ids = sorted(
                    tid
                    for tid in (existing_backup.get("modified_backup") or {})
                    if tid in unchanged_set and tid in accepted_by_id
                )
                write_tables += [accepted_by_id[tid] for tid in restore_ids]
                if restore_ids:
                    logger.info(
                        "Re-scan restoring %d table(s) back to their approved version for %s",
                        len(restore_ids),
                        datasource_id,
                    )
            # Approved tables that have no metadata at all (see
            # needs_enrichment_backfill): tables approved while enrichment was off,
            # or ones an earlier enrichment run failed on. Every other approved item
            # is kept as approved, which left these empty forever, so reset their
            # empty items to PENDING_REVIEW for enrichment to fill and the steward
            # to review, as after a first scan. Only when enrichment will run:
            # otherwise this would park the source in RESCAN_REVIEW with nothing
            # new to review. The marked version replaces whatever the write set
            # already holds for the table, so a modified table keeps its merge and
            # only gains the reset.
            backfill_ids: list[str] = []
            if bool(item.get("metadataEnrichmentEnabled", True)):
                candidate_ids = list(diff.unchanged) + [c.table_id for c in diff.modified]
                backfill_ids = sorted(tid for tid in candidate_ids if needs_enrichment_backfill(accepted_by_id[tid]))
            if backfill_ids:
                write_by_id = {t.table_id: t for t in write_tables}
                for tid in backfill_ids:
                    write_by_id[tid] = mark_for_enrichment_backfill(write_by_id.get(tid) or accepted_by_id[tid])
                write_tables = list(write_by_id.values())
                logger.info(
                    "Re-scan sending %d approved table(s) with no metadata back through enrichment for %s",
                    len(backfill_ids),
                    datasource_id,
                )
            write_metadata = DiscoveredMetadata(tables=write_tables)

            # Recompute the approved count for the post-merge live state. The merge
            # resets every modified and added table to PENDING_REVIEW and leaves
            # unchanged tables' approval intact, so only unchanged-and-approved
            # tables still count. Added tables are new/pending; removed tables are
            # excluded to match the fresh `tablesDiscovered` denominator. Written to
            # the source row below — without it the row keeps the pre-rescan count
            # through the whole RESCAN_REVIEW window and per-table reviews then apply
            # their +/-1 adjustment on a stale base. Backfilled tables are PENDING
            # now, so they drop out of the count too.
            unchanged_ids = set(diff.unchanged) - set(backfill_ids)
            rescan_tables_approved = sum(
                1
                for t in accepted
                if t.table_id in unchanged_ids and t.business_metadata.review_status == ReviewStatus.APPROVED
            )

            # Tables a prior (still-open) re-scan added that are gone from this
            # fresh scan. reconstruct_approved_baseline drops them from the
            # baseline and they are absent from the fresh scan, so diff_tables
            # files them under neither added nor removed and their live assets
            # would be stranded across this review. Carry them into the backup so
            # a review outcome reaps them (approve via removed_tables, reject via
            # added_tables). Empty unless an open prior re-scan's backup exists.
            fresh_table_ids = {t.table_id for t in metadata.tables}
            orphaned_added = [
                tid for tid in (existing_backup or {}).get("added_tables", []) if tid not in fresh_table_ids
            ]
            # Nothing for the steward to review iff the fresh diff is empty, no
            # orphaned added tables were carried forward, and no table went back
            # through enrichment. Drives the no-drift auto-return to APPROVED (read
            # by enrichment via reviewNeeded).
            rescan_review_needed = diff.has_changes or bool(orphaned_added) or bool(backfill_ids)

            # Back up the pre-rescan state to S3 BEFORE the merge overwrites any
            # live asset. This blob is the only durable record of what the re-scan
            # changed (the diff is otherwise discarded) and is what approve (delete
            # removed) and reject (restore modified, delete added) read back.
            # Needed when the diff has changes, there are orphaned added tables to
            # reap, or a table goes back through enrichment; a re-scan with none of
            # these writes none.
            if rescan_review_needed:
                if not BUCKET_NAME:
                    raise RuntimeError(
                        "BUCKET_NAME is not set; cannot write the re-scan backup that "
                        "approve/reject rollback depends on. Refusing to overwrite live assets."
                    )
                # The counts a reject restores. When the baseline was rebuilt from an
                # existing backup, the row's counts may already belong to the run that
                # backup came from (a failed run rewrites lastScanAt / lastScanJobId,
                # and one that got past discovery also lowered tablesApproved), so keep
                # the backup's own, saved before that run changed anything. A backup
                # without a summary falls back to the row.
                prior_summary = dict((existing_backup or {}).get("source_summary") or {}) or {
                    k: item[k]
                    for k in ("tablesDiscovered", "discoveredSchemas", "lastScanAt", "lastScanJobId", "tablesApproved")
                    if k in item
                }
                backup = build_rescan_backup(
                    diff,
                    accepted,
                    source_id=source_id,
                    scan_job_sk=scan_job_sk,
                    prior_summary=prior_summary,
                    orphaned_added_tables=orphaned_added,
                    backfilled_tables=backfill_ids,
                )
                backup_key = backup_s3_key(source_id)
                upload_json(get_s3_client(), BUCKET_NAME, backup_key, backup)
                logger.info("Re-scan backup written to s3://%s/%s", BUCKET_NAME, backup_key)
                # Recorded BEFORE the merge below touches a live asset. If this run
                # fails from here on, the live assets are an unreviewed merge and the
                # blob above is the approved pre-image, so a retry must rebuild its
                # baseline from the blob (hadOpenRescan), not from the live assets.
                # Raising here fails the scan before anything is overwritten,
                # which leaves the live assets as the baseline the retry will assume.
                _get_ds_dao().update(
                    key=source_key,
                    update_fields={BACKUP_SCAN_JOB_FIELD: scan_job_sk},
                    condition="attribute_exists(PK)",
                )

        write_result = write_to_datazone(
            domain_id=SMUS_DOMAIN_ID,
            project_id=project_id,
            metadata=write_metadata,
            data_source_id=datasource_id,
        )

        # The baseline came from an existing backup and this run leaves nothing to
        # review: no new backup replaced it, and the source goes back to APPROVED, so
        # that backup is stale now. Delete it once the live assets hold the approved
        # versions again, so it cannot drive a later baseline.
        if is_rescan and existing_backup and not rescan_review_needed:
            _delete_existing_backup(source_id)
        # Update scan job with discovery counts (the full fresh scan).
        scan_job_update: dict[str, Any] = {
            "tablesDiscovered": len(metadata.tables),
            "columnsDiscovered": metadata.total_columns,
        }
        # A connector that reads each table separately can lose a table without
        # failing the scan, and that table reaches review with no columns, no
        # comments, and no keys while enrichment backfills AI descriptions over
        # the gap. Recording it on the scan job makes the degradation visible to
        # the steward reviewing the result rather than only to whoever reads the
        # logs.
        if metadata.failed_tables:
            scan_job_update["tablesFailed"] = len(metadata.failed_tables)
            scan_job_update["failedTables"] = metadata.failed_tables[:_MAX_REPORTED_FAILED_TABLES]
        # A filter written as a regex matches nothing (filters are globs) and the
        # scan still succeeds; record why so the steward can see it had no effect.
        if metadata.filter_warnings:
            scan_job_update["filterWarnings"] = metadata.filter_warnings
        _get_scan_dao().update(
            key=scan_job_key,
            update_fields=scan_job_update,
            condition="attribute_exists(PK)",
        )

        emit_metric("ScanDuration", (time.monotonic() - scan_start) * 1000, "Milliseconds", SourceType=source_type)
        emit_metric("TablesDiscovered", len(metadata.tables), "Count", SourceType=source_type)
        if metadata.failed_tables:
            emit_metric("TablesFailed", len(metadata.failed_tables), "Count", SourceType=source_type)
            logger.warning(
                "Discovery completed with %d unreadable table(s) for %s: %s",
                len(metadata.failed_tables),
                datasource_id,
                metadata.failed_tables[:_MAX_REPORTED_FAILED_TABLES],
            )

        # Update the source record's summary fields with THIS scan's results.
        # Written on a RE-SCAN too: showing the previous scan's counts after an
        # explicit re-scan is wrong, not merely stale. During review the source
        # is in RESCAN_REVIEW (out of the APPROVED gate), so consumers ignore it
        # meanwhile; a reject restores these pre-rescan counts from the S3 backup
        # (captured above), and an approve keeps them.
        discovered_schemas = sorted({t.database for t in metadata.tables if t.database})
        source_update: dict[str, Any] = {
            "tablesDiscovered": len(metadata.tables),
            # Distinct schemas (Athena databases for federated JDBC catalogs);
            # used by the federation step to scope Lake Formation grants.
            "discoveredSchemas": discovered_schemas,
            "lastScanAt": datetime.now(UTC).isoformat(),
            "lastScanJobId": scan_job_sk,
        }
        # A connector-backed source is ONE known schema, written on the record at create,
        # and a scan that found no tables must not erase it: serve's namespace-qualifier
        # check builds `federated_catalog_schemas` from this list, so an empty list has
        # every catalog-qualified reference to the source DENIED with no fallback, and
        # repairing it needs a drift re-scan plus a steward review.
        #
        # Zero tables is not exotic here: an over-narrow `tableFilter` does it, and so does
        # a credential with BROWSE but not SELECT, where every DESCRIBE lands in
        # `failed_tables` and the scan still succeeds.
        #
        # Scoped to the connector-backed set rather than applied to every sub-type: for
        # federated JDBC the discovered set is the authoritative one (schemas really can
        # come and go between scans, and the federation step grants against exactly this
        # list), so suppressing an empty write there would mask a real drift.
        if (
            source_type in CONNECTOR_BACKED_SUB_TYPES
            and not discovered_schemas
            and (item.get("discoveredSchemas") or [])
        ):
            logger.warning(
                "discovered_schemas_write_suppressed_empty",
                extra={
                    "datasource_id": datasource_id,
                    "retained": item.get("discoveredSchemas"),
                    "failed_table_count": len(metadata.failed_tables),
                },
            )
            source_update.pop("discoveredSchemas")
        # Native Glue sources are queryable via AwsDataCatalog as soon as
        # they're scanned. JDBC sources become queryable only after the
        # federation step provisions the catalog, so that handler sets
        # `queryable` for them.
        #
        # Except a Glue source whose declared catalog is not this account's root
        # catalog (a foreign account, or a nested catalog): the federation step
        # refuses its grant and records `queryable: false`, so marking it true
        # here would open serve's SQL scope to the same-named local database
        # until that step runs, and leave it open if the step fails. It would
        # also make the delete path's revoke, which is gated on `queryable`,
        # act on a database this deployment never granted for.
        if source_type == SourceSubType.GLUE_DATABASE:
            target_error = native_grant_target_error(config.get("catalogId", ""))
            if target_error is None:
                source_update["queryable"] = True
            else:
                logger.info(
                    "glue_queryable_withheld_declared_catalog",
                    extra={"datasource_id": datasource_id, "reason": target_error},
                )
        # On a re-scan, refresh the approved count to the post-merge live state
        # (computed above). Omitted on a first scan so the create-time 0 and any
        # per-table review increments are not clobbered.
        if is_rescan:
            source_update["tablesApproved"] = rescan_tables_approved
        _get_ds_dao().update(
            key=source_key,
            update_fields=source_update,
            condition="attribute_exists(PK)",
        )

    except Exception as exc:
        permanent = is_permanent_scan_error(exc)
        logger.exception("Discovery failed for datasource %s (permanent=%s)", datasource_id, permanent)
        # The failure-path write is fenced. A failed condition (deleted source, or a
        # newer run) is expected and logged at INFO; any other DynamoDB error is logged
        # with the IDs. The original discovery error is still raised below.
        try:
            failure_fields: dict[str, Any] = {
                "status": SourceStatus.SCAN_FAILED,
                "lastScanJobId": scan_job_sk,
                "lastScanAt": datetime.now(UTC).isoformat(),
            }
            # A non-retryable (definite) secret-binding refusal means the secret is
            # no longer bound to this namespace: its tag is absent, malformed, or
            # does not list the namespace, the ARN is malformed, or DescribeSecret
            # was refused outright (AccessDenied/ResourceNotFound). Clear `queryable`
            # so serve stops routing to the source at once — a shared or re-bound
            # secret can otherwise keep the IAM grant alive, so leaving the row
            # queryable would let the removed namespace keep reading it (both the
            # direct-JDBC and Athena federation routes consult `queryable`). A
            # retryable verdict (an unresolved deployment account, or a throttled,
            # timed-out or 5xx DescribeSecret) is an infrastructure hiccup, not a
            # revocation, so it leaves the flag alone for the next scan.
            if isinstance(exc, SecretNamespaceBindingError) and not exc.verdict.retryable:
                failure_fields["queryable"] = False
            _get_ds_dao().update(
                key=source_key,
                update_fields=failure_fields,
                **scan_run_fence(scan_job_sk),
            )
        except ClientError as write_exc:
            if write_exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                logger.info(
                    "Discovery left source %s as it is (deleted, or taken by a newer scan run) for scan job %s.",
                    datasource_id,
                    scan_job_sk,
                )
            else:
                logger.exception(
                    "Discovery could not mark source %s SCAN_FAILED for scan job %s.",
                    datasource_id,
                    scan_job_sk,
                )
        _get_scan_dao().update(
            key=scan_job_key,
            # Returned to callers by GetSourceScanJob / ListSourceScanJobs, so it
            # carries the client-safe text, not the raw exception (logged above).
            update_fields={"errorMessage": client_safe_error(exc), CLIENT_SAFE_FLAG: is_client_safe(exc)},
            condition="attribute_exists(PK)",
            raise_on_error=False,
        )
        raise (PermanentScanError if permanent else TransientScanError)(str(exc)) from exc

    return {
        "datasourceId": datasource_id,
        "scanJobId": scan_job_id,
        "namespaceId": namespace_id,
        "scanType": scan_type,
        "tablesDiscovered": len(metadata.tables),
        "columnsDiscovered": metadata.total_columns,
        "assetsCreated": write_result.get("assets_created", 0),
        # String "true"/"false" (matches isRescan) so the enrichment container
        # override can pass it as an env var. A re-scan reporting "false" returns
        # the source straight to APPROVED instead of RESCAN_REVIEW. Always True on
        # a first scan (enrichment ignores it unless isRescan).
        "reviewNeeded": "true" if rescan_review_needed else "false",
    }


def _external_id(namespace_id: str, config: dict) -> str:
    """ExternalId COA presents when assuming a customer datasource-access role.

    Derived from the requesting namespace, never read from the request. The role
    ARN is caller-supplied, so this is what stops a caller with ``manageSource``
    on one namespace from pointing a source at another tenant's
    ``*-datasource-access-*`` role and reading its data (confused deputy).

    The derivation itself lives in ``coa_common.constants.datasource_external_id``
    because the control plane shows the same value to the customer for their trust
    policy — the two must not drift.

    LEGACY BRIDGE: sources onboarded before this control carry an operator-chosen
    ``externalId`` in their stored configuration which their trust policy pins;
    those keep working until the trust policy is migrated to the derived value.
    New and updated sources never store the field (``database_routes`` strips it),
    so a stored value can only predate this change. Delete this branch once no
    stored configuration carries ``externalId``.
    """
    stored = str(config.get("externalId") or "").strip()
    if stored:
        logger.warning(
            "datasource_legacy_external_id namespace_id=%s — migrate the role trust policy to the derived ExternalId",
            namespace_id,
        )
        return stored
    return datasource_external_id(namespace_id)


def _discover(
    connector: MetadataConnector,
    config: dict,
    datasource_id: str,
    namespace_id: str,
    source_type: str = "",
    source_item: dict[str, Any] | None = None,
) -> DiscoveredMetadata:
    """Run discovery with the given connector and configuration.

    ``source_item`` is the sources-table record. It carries attributes that are
    not part of the stored ``configuration`` blob — notably the Athena data
    catalog name a custom-connector source is registered under, which the control
    plane derives at create time rather than accepting from the caller.
    """
    item = source_item or {}
    connector_config = {
        "database_name": config["databaseName"],
        # Custom-connector (CUSTOM_CONNECTOR) sources only. Read from the source
        # record, not from `config`: the name is derived by the control plane and
        # stored as a top-level attribute, so it is not in the configuration blob
        # the caller supplied. Other connectors ignore it.
        "athena_data_catalog_name": item.get("athenaDataCatalogName", ""),
        "catalog_id": config.get("catalogId", ""),
        "region": config.get("region", AWS_REGION),
        "cross_account_role_arn": config.get("crossAccountRoleArn"),
        # ExternalId presented on the cross-account assume (JDBC secret fetch +
        # Glue metadata read). Derived from the namespace, NOT from the request.
        "external_id": _external_id(namespace_id, config),
        # JDBC-only — passed through for schema-aware discovery (PG/Redshift).
        # Glue connector ignores these.
        "schema_filter": config.get("schemaFilter"),
        "schema_exclude_filter": config.get("schemaExcludeFilter"),
        "table_filter": config.get("tableFilter"),
        "table_exclude_filter": config.get("tableExcludeFilter"),
        # JDBC connection fields (no-op for Glue)
        "host": config.get("host"),
        "port": config.get("port"),
        "engine": config.get("engine"),
        "credential_secret_arn": config.get("credentialSecretArn"),
        # Snowflake-only: warehouse (required for INFORMATION_SCHEMA) + optional role.
        "warehouse": config.get("warehouse"),
        "role": config.get("role"),
        "data_source_id": datasource_id,
        "namespace_id": namespace_id,
        # Carried only so `CustomConnector`, which serves CUSTOM_CONNECTOR and
        # DATABRICKS_SQL_WAREHOUSE alike, can name the right one in an error message.
        # Nothing branches on it.
        "source_sub_type": item.get("sourceSubType", ""),
    }

    # Re-check the Glue target's namespace ownership here, not only at
    # source-create. This is the last gate before the connector reads the Glue
    # catalog, samples rows through Athena and — in strict-LF accounts — grants
    # itself Lake Formation access, and it is reached from the stored
    # configuration blob rather than from the checked request, so it holds even if
    # a future write path stops going through the control-plane check.
    #
    # ``lf_self_grant_allowed`` carries the same verdict into the connector: the
    # self-grant assumes a Lake Formation admin role, so it must be positively
    # authorized rather than merely not-forbidden. See
    # ``coa_sources.database.glue_ownership``.
    if item.get("sourceSubType") == SourceSubType.GLUE_DATABASE:
        # A refusal raises GlueOwnershipError, a ClientSafeError: it propagates
        # as-is so the scan job stores the steward-facing message (and the tag
        # command it carries) without rewording.
        assert_namespace_may_catalog(
            _get_ds_dao(),
            namespace_id=namespace_id,
            catalog_id=connector_config["catalog_id"],
            database_name=connector_config["database_name"],
            region=connector_config["region"],
            cross_account_role_arn=connector_config["cross_account_role_arn"],
        )
        connector_config["lf_self_grant_allowed"] = True

    # Re-check a CUSTOM_CONNECTOR's namespace binding from the STORED ARN before the
    # Lambda is invoked; see coa_sources.database.connector_binding for the rule and the
    # three enforcement points. DATABRICKS_SQL_WAREHOUSE is bound through the customer's
    # role, not a per-function tag, so it is excluded here.
    if item.get("sourceSubType") == SourceSubType.CUSTOM_CONNECTOR:
        try:
            require_connector_namespace_binding(config.get("connectorFunctionArn"), namespace_id, datasource_id)
        except ConnectorBindingError:
            # Write queryable:false (serve gates on that attribute, not status) then
            # re-raise. If the write itself fails, serve keeps routing to the catalog,
            # so log it tied to the source rather than dropping it — then still re-raise
            # the binding error so the scan fails with the steward-facing message.
            source_id = datasource_id.removeprefix("DS#")
            try:
                _get_ds_dao().update(
                    key={"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
                    update_fields={"queryable": False},
                    condition="attribute_exists(PK)",
                )
            except ClientError:
                logger.warning(
                    "custom_connector_disable_failed",
                    extra={"namespace_id": namespace_id, "datasource_id": datasource_id},
                    exc_info=True,
                )
            raise

    validate_start = time.monotonic()
    test_result = connector.test_connection(connector_config)
    emit_metric("ValidationLatency", (time.monotonic() - validate_start) * 1000, "Milliseconds", SourceType=source_type)
    emit_metric(
        "ConnectionValidation",
        1,
        "Count",
        SourceType=source_type,
        Result="Success" if test_result.success else "Failure",
    )
    if not test_result.success:
        raise RuntimeError(
            f"Connection test failed: {test_result.message} "
            f"checks={json.dumps([c.__dict__ for c in test_result.checks])}"
        )

    discover_start = time.monotonic()
    metadata = connector.discover_metadata(connector_config)
    emit_metric("DiscoveryDuration", (time.monotonic() - discover_start) * 1000, "Milliseconds", SourceType=source_type)
    return metadata


def _get_project_id(namespace_id: str) -> str:
    """Resolve the DataZone project ID for a namespace."""
    item = _get_ns_dao().get({"PK": f"NS#{namespace_id}", "SK": "METADATA"})
    if not item or "dataZoneProjectId" not in item:
        raise ValueError(f"Namespace {namespace_id} not found or missing dataZoneProjectId")
    return item["dataZoneProjectId"]
