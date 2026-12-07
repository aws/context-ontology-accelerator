# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run cleanup Lambda: the source-item and staging steps of a stop cleanup.

The run cleanup workflow removes one stopped run. Its graph
step runs the graph-cleanup ECS task in run-scoped mode; this Lambda does the
rest, selected by ``action``:

``delete_staging``
    Delete exactly ``<ns>/staging/<ds>/<runId>/`` (step 4), then check that it
    is empty. Never the source's whole staging prefix, which other runs and the
    raw uploads share. A run stopped during preprocessing can still be writing
    there until its preprocessing task exits: Step Functions stops the ECS task
    when the execution is stopped, within the task's stop timeout. A prefix that
    is not empty right after the delete raises ``StagingNotEmptyError``, which
    the workflow retries with backoff for longer than that. The check is one listing, so a
    write that lands only after a passing check is not caught.
``finalize_stop``
    ``SET status = SCAN_STOPPED`` and ``DELETE retiredRunIds :run`` (step 5),
    conditioned on the source still being ``STOPPING`` for this run and cleanup
    attempt. A condition failure is a normal outcome, not an error: the source
    was deleted, or a later attempt owns it, and there is nothing to record.
``fail_stop``
    The workflow's failure branch: ``STOP_FAILED`` under the same condition.

The same Lambda is the reaper. An EventBridge rule sends it every
cleanup execution that ends ``FAILED``, ``TIMED_OUT`` or ``ABORTED``. The last two
never reach the failure branch, so without the reaper such a source would stay
``STOPPING`` with nothing left to end it.

``errorMessage`` on ``STOP_FAILED`` is a fixed sentence plus the Step Functions
error name. The raw ``Cause`` can hold an ECS task description with network and
environment details, which is not for namespace users; it stays in the
execution history.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from typing import Any

import structlog
from botocore.exceptions import ClientError
from coa_common.constants import (
    CANCELLATION_STATE_REQUESTED,
    SOURCE_STATUS_SCAN_STOPPED,
    SOURCE_STATUS_STOP_FAILED,
    SOURCE_STATUS_STOPPING,
    run_staging_prefix,
    validate_namespace_id,
    validate_source_id,
)
from coa_common.dao import DynamoDBDAO
from coa_common.logging import setup_logging
from coa_common.metrics import emit_metric

from coa_sources.documents.deletion.cleanup_handler import _delete_s3_prefix, _get_s3

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

_SOURCES_TABLE: str = os.environ.get("SOURCES_TABLE", "")
_AWS_REGION: str = os.environ.get("AWS_REGION", "us-east-1")
_METRIC_NAMESPACE = "COA/Sources"

_STOPPING = SOURCE_STATUS_STOPPING
_SCAN_STOPPED = SOURCE_STATUS_SCAN_STOPPED
_STOP_FAILED = SOURCE_STATUS_STOP_FAILED

_RUN_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# A Step Functions error name is caller-visible text in errorMessage; keep it to a
# short identifier so nothing else can ride along.
_ERROR_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_REAPED_STATUSES = frozenset({"FAILED", "TIMED_OUT", "ABORTED"})

# The cleanup's own fence: the source is still STOPPING, with this run and
# generation, its stop still REQUESTED, under this cleanup attempt. A later
# attempt (a stop that restarted a failed cleanup) bumps stopCleanupAttempt, so
# a late write of an earlier attempt, including the reaper's for that attempt,
# cannot touch it.
_CLEANUP_FENCE = (
    "#status = :stopping AND #run = :run AND #generation = :generation AND #cancel = :requested AND #attempt = :attempt"
)
_CLEANUP_FENCE_NAMES = {
    "#status": "status",
    "#run": "currentRunId",
    "#generation": "ingestionGeneration",
    "#cancel": "cancellationState",
    "#attempt": "stopCleanupAttempt",
}

_dao: DynamoDBDAO | None = None


def _get_dao() -> DynamoDBDAO:
    global _dao
    if _dao is None:
        _dao = DynamoDBDAO(_SOURCES_TABLE, region=_AWS_REGION)
    return _dao


class InvalidCleanupInputError(ValueError):
    """The cleanup input does not name one document source run."""


class StagingNotEmptyError(RuntimeError):
    """Objects appeared under the run's staging prefix after it was deleted.

    The class name is the Step Functions error name the workflow retries on.
    """


def _parse_target(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalise the run a cleanup step acts on."""
    namespace_id = str(payload.get("namespace_id") or "")
    doc_source_id = str(payload.get("doc_source_id") or "")
    run_id = str(payload.get("run_id") or "")
    try:
        validate_namespace_id(namespace_id, "namespace_id")
        validate_source_id(doc_source_id, "doc_source_id")
    except ValueError as exc:
        raise InvalidCleanupInputError(str(exc)) from exc
    if not _RUN_ID_RE.match(run_id):
        raise InvalidCleanupInputError(f"Invalid run_id: {run_id!r}")
    try:
        generation = int(payload["ingestion_generation"])
        attempt = int(payload["cleanup_attempt"])
    except (KeyError, TypeError, ValueError) as exc:
        raise InvalidCleanupInputError("ingestion_generation and cleanup_attempt must be integers") from exc
    if generation < 1 or attempt < 1:
        raise InvalidCleanupInputError("ingestion_generation and cleanup_attempt must be at least 1")
    return {
        "namespace_id": namespace_id,
        "doc_source_id": doc_source_id,
        "run_id": run_id,
        "generation": generation,
        "attempt": attempt,
        "key": {"PK": f"NS#{namespace_id}", "SK": f"SRC#{doc_source_id}"},
    }


def _fence_values(target: dict[str, Any]) -> dict[str, Any]:
    return {
        ":stopping": _STOPPING,
        ":run": target["run_id"],
        ":generation": target["generation"],
        ":requested": CANCELLATION_STATE_REQUESTED,
        ":attempt": target["attempt"],
    }


def _is_condition_failure(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _delete_staging(payload: dict[str, Any]) -> dict[str, Any]:
    target = _parse_target(payload)
    bucket = str(payload.get("bucket_name") or "")
    if not bucket:
        raise InvalidCleanupInputError("bucket_name is required")
    prefix = run_staging_prefix(target["namespace_id"], target["doc_source_id"], target["run_id"])
    deleted = _delete_s3_prefix(bucket, prefix)
    logger.info("run_staging_deleted", doc_source_id=target["doc_source_id"], run_id=target["run_id"], deleted=deleted)
    # S3 lists are strongly consistent, so anything listed now was written after
    # the delete, by a writer of the stopped run that has not finished yet.
    if _get_s3().list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1).get("KeyCount", 0):
        logger.warning(
            "run_staging_written_after_delete", doc_source_id=target["doc_source_id"], run_id=target["run_id"]
        )
        raise StagingNotEmptyError(f"objects were written under {prefix} after it was deleted")
    return {"deleted": deleted}


def _seconds_since(iso: Any) -> float | None:
    if not isinstance(iso, str) or not iso:
        return None
    try:
        started = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return max(0.0, (datetime.now(UTC) - started).total_seconds())


def _finalize_stop(payload: dict[str, Any]) -> dict[str, Any]:
    target = _parse_target(payload)
    dao = _get_dao()
    try:
        dao.update(
            target["key"],
            {"status": _SCAN_STOPPED},
            delete_from_sets={"retiredRunIds": {target["run_id"]}},
            condition=_CLEANUP_FENCE,
            condition_values=_fence_values(target),
            condition_names=_CLEANUP_FENCE_NAMES,
        )
    except ClientError as exc:
        if not _is_condition_failure(exc):
            raise
        latest = dao.get(target["key"], consistent_read=True)
        if (
            latest
            and latest.get("status") == _SCAN_STOPPED
            and latest.get("currentRunId") == target["run_id"]
            and int(latest.get("ingestionGeneration") or 0) == target["generation"]
        ):
            # A retry of this step after its update landed.
            return {"finalized": True}
        logger.warning(
            "run_cleanup_finalize_superseded",
            doc_source_id=target["doc_source_id"],
            run_id=target["run_id"],
            status=(latest or {}).get("status"),
        )
        emit_metric(_METRIC_NAMESPACE, "FencedWriteRejected", 1, "Count", Writer="RunCleanup")
        return {"finalized": False}

    elapsed = _seconds_since(payload.get("stop_requested_at"))
    if elapsed is not None:
        emit_metric(_METRIC_NAMESPACE, "StopToQuiescentSeconds", elapsed, "Seconds")
    logger.info(
        "ingestion_stop_completed",
        doc_source_id=target["doc_source_id"],
        run_id=target["run_id"],
        generation=target["generation"],
        attempt=target["attempt"],
    )
    return {"finalized": True}


def _error_name(raw: Any) -> str:
    name = str(raw or "")
    return name if _ERROR_NAME_RE.match(name) else "Unknown"


def stop_failed_message(error_name: str) -> str:
    """The ``errorMessage`` a ``STOP_FAILED`` source shows."""
    return (
        f"STOP_CLEANUP_FAILED: the stopped run's data could not be removed ({_error_name(error_name)}). "
        "Stop the ingestion again to retry, or delete the source."
    )


def _record_stop_failed(target: dict[str, Any], error_name: str) -> bool:
    """Write ``STOP_FAILED`` under the cleanup fence. Return whether it landed."""
    try:
        _get_dao().update(
            target["key"],
            {"status": _STOP_FAILED, "errorMessage": stop_failed_message(error_name)},
            condition=_CLEANUP_FENCE,
            condition_values=_fence_values(target),
            condition_names=_CLEANUP_FENCE_NAMES,
        )
    except ClientError as exc:
        if not _is_condition_failure(exc):
            raise
        logger.info(
            "stop_failed_write_superseded",
            doc_source_id=target["doc_source_id"],
            run_id=target["run_id"],
            attempt=target["attempt"],
        )
        return False
    emit_metric(_METRIC_NAMESPACE, "StopFailed", 1, "Count")
    logger.warning(
        "ingestion_stop_failed",
        doc_source_id=target["doc_source_id"],
        run_id=target["run_id"],
        attempt=target["attempt"],
        error=_error_name(error_name),
    )
    return True


def _fail_stop(payload: dict[str, Any]) -> dict[str, Any]:
    target = _parse_target(payload)
    raw_error = payload.get("error")
    error: dict[str, Any] = raw_error if isinstance(raw_error, dict) else {}
    emit_metric(_METRIC_NAMESPACE, "RunCleanupFailed", 1, "Count")
    return {"recorded": _record_stop_failed(target, str(error.get("Error") or ""))}


def _reap(event: dict[str, Any]) -> dict[str, Any]:
    """EventBridge target: end a cleanup execution that closed without finishing."""
    detail = event.get("detail") or {}
    status = str(detail.get("status") or "")
    if status not in _REAPED_STATUSES:
        return {"recorded": False}
    try:
        payload = json.loads(detail.get("input") or "{}")
        target = _parse_target(payload)
    except (json.JSONDecodeError, TypeError, InvalidCleanupInputError):
        # Not a stop cleanup input; nothing on any source to end.
        logger.warning("run_cleanup_reaper_unparseable_input", execution_arn=detail.get("executionArn"))
        return {"recorded": False}
    error_name = str(detail.get("error") or ("States.Timeout" if status == "TIMED_OUT" else status))
    recorded = _record_stop_failed(target, error_name)
    # A FAILED execution normally went through the failure branch, which already
    # counted it. TIMED_OUT and ABORTED never do, and a FAILED one whose source was
    # still STOPPING here did not get recorded by the branch either.
    if recorded or status != "FAILED":
        emit_metric(_METRIC_NAMESPACE, "RunCleanupFailed", 1, "Count")
    return {"recorded": recorded}


_ACTIONS = {
    "delete_staging": _delete_staging,
    "finalize_stop": _finalize_stop,
    "fail_stop": _fail_stop,
}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point for the workflow steps and the EventBridge reaper."""
    if event.get("detail-type") == "Step Functions Execution Status Change":
        return _reap(event)
    action = event.get("action")
    step = _ACTIONS.get(str(action))
    if step is None:
        raise InvalidCleanupInputError(f"Unknown run cleanup action: {action!r}")
    return step(event)
