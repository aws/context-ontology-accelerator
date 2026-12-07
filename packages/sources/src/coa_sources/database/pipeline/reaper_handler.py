# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

r"""Source-scan reaper — terminal-status safety net for abnormally-ended executions.

The database and document Step Functions state machines write ``SCAN_FAILED``
via their in-machine error chains only on *catchable* task errors. Execution-
level failures — the state-machine ``timeout`` firing as ``ExecutionTimedOut``,
an operator ``StopExecution`` (``ABORTED``), or an otherwise ``FAILED``
execution that no state caught — are NOT catchable in-machine, so the source is
stranded in an active status (``SCANNING``/``ENRICHING``/...) with no terminal-
status write, leaving it undeletable and un-rescannable.

This handler is the out-of-band backstop. It is triggered by an EventBridge
rule on the state machine's *execution status change* and drives the source to
``SCAN_FAILED`` when — and only when — the row is still in a status the run
holds and still names the execution's run (idempotent no-op otherwise, so it is
safe against the in-machine write having already run, against redelivery, and
against a late event of an earlier run).

EventBridge input shape ("Step Functions Execution Status Change",
``source == "aws.states"``)::

    {
        "detail-type": "Step Functions Execution Status Change",
        "source": "aws.states",
        "detail": {
            "executionArn": "arn:aws:states:...:execution:<sm>:<name>",
            "stateMachineArn": "arn:aws:states:...:stateMachine:<sm>",
            "name": "<execution-name>",
            "status": "TIMED_OUT" | "ABORTED" | "FAILED" | ...,
            "input": "{\"namespaceId\": \"...\", \"sourceId\": \"...\", ...}",
            ...
        }
    }

``detail.input`` is the ORIGINAL ``StartExecution`` input, verbatim, as a JSON
string. Database scans use ``namespaceId``/``sourceId``; document ingestion
uses ``namespace_id``/``doc_source_id``. Both carry the bare source ID and map
to the same sources-table key
``{"PK": "NS#<namespaceId>", "SK": "SRC#<sourceId>"}``.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from typing import Any

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError
from coa_common.constants import (
    DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR,
    DOC_INGESTION_SEMAPHORE_PK,
    DOC_INGESTION_SEMAPHORE_SK,
    DOC_INGESTION_SLOT_ACQUIRED_AT_PREFIX,
    RUN_FENCE_CONDITION,
    RUN_FENCE_NAMES,
    run_fence_values,
)
from coa_common.dao import DynamoDBDAO
from coa_control_plane_server.models.source_status import SourceStatus

from coa_sources.database.scan_run import CURRENT_SCAN_JOB_FIELD, scan_run_fence

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

SOURCES_TABLE = os.environ["SOURCES_TABLE"]
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
DOC_INGESTION_STATE_MACHINE_ARN = os.environ.get("DOC_INGESTION_STATE_MACHINE_ARN", "")

# The active statuses a scan or ingestion run holds. Any other active status
# (DELETING) belongs to another workflow, which writes its own outcome.
_RUN_STATUSES: frozenset[str] = frozenset(
    {
        SourceStatus.REGISTERED,
        SourceStatus.SCANNING,
        SourceStatus.SCANNING_ENTITY_EXTRACTION,
        SourceStatus.SCANNING_KG_BUILD,
        SourceStatus.ENRICHING,
    }
)

_dao: DynamoDBDAO | None = None
_semaphore_table = None


def _get_dao() -> DynamoDBDAO:
    global _dao
    if _dao is None:
        _dao = DynamoDBDAO(SOURCES_TABLE, region=AWS_REGION)
    return _dao


def _get_semaphore_table():
    """Return the sources table through the DynamoDB resource interface."""
    global _semaphore_table
    if _semaphore_table is None:
        _semaphore_table = boto3.resource("dynamodb", region_name=AWS_REGION).Table(SOURCES_TABLE)
    return _semaphore_table


def _release_document_execution_slot(execution_name: str) -> bool:
    """Release one document-workflow slot; a retried or redelivered event is harmless.

    Removes the slot's acquisition time with it (the trigger writes both in one
    update), so the semaphore item does not gain an attribute per ingestion.
    """
    table = _get_semaphore_table()
    active = DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR
    try:
        table.update_item(
            Key={
                "PK": DOC_INGESTION_SEMAPHORE_PK,
                "SK": DOC_INGESTION_SEMAPHORE_SK,
            },
            UpdateExpression="DELETE #active :execution_set REMOVE #acquired",
            ConditionExpression=Attr(active).contains(execution_name),
            ExpressionAttributeNames={
                "#active": active,
                "#acquired": f"{DOC_INGESTION_SLOT_ACQUIRED_AT_PREFIX}{execution_name}",
            },
            ExpressionAttributeValues={":execution_set": {execution_name}},
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        logger.exception(
            "Reaper: failed to release document-ingestion slot for %s; requesting retry.",
            execution_name,
        )
        raise


def _parse_timestamp(value: object) -> datetime | None:
    """Parse an EventBridge/DynamoDB ISO timestamp, returning ``None`` if absent."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def handler(event: dict[str, Any], context: Any) -> None:
    """Lambda entry point — EventBridge Step Functions execution status change.

    Parses the database or document input key shape and, if the source is still
    on the execution's run in a status the run holds, marks it ``SCAN_FAILED``.
    A malformed event (unparseable input or missing keys) is logged and ignored —
    never raised — so a single bad event cannot poison the rule for every
    subsequent one.
    """
    detail = event.get("detail", {})
    status = detail.get("status", "UNKNOWN")
    execution_arn = detail.get("executionArn", "unknown")
    state_machine_arn = detail.get("stateMachineArn", "")

    # The document rule includes every terminal status because the workflow slot
    # must be released on success as well as failure. Release before parsing the
    # original input: capacity recovery must not depend on source-status repair.
    if DOC_INGESTION_STATE_MACHINE_ARN and state_machine_arn == DOC_INGESTION_STATE_MACHINE_ARN:
        execution_name = detail.get("name") or str(execution_arn).rsplit(":", 1)[-1]
        released = _release_document_execution_slot(execution_name)
        logger.info(
            "Reaper: document-ingestion slot release for %s (%s): %s.",
            execution_name,
            status,
            "released" if released else "already absent",
        )
        if status == "SUCCEEDED":
            return

    raw_input = detail.get("input")
    if not raw_input:
        logger.warning(
            "Reaper: execution %s ended %s but carried no detail.input; nothing to reap.",
            execution_arn,
            status,
        )
        return

    try:
        execution_input = json.loads(raw_input)
    except (json.JSONDecodeError, TypeError) as exc:
        logger.warning(
            "Reaper: execution %s ended %s with unparseable detail.input (%s); skipping.",
            execution_arn,
            status,
            exc,
        )
        return

    # Valid JSON that is not an object (e.g. "123", [], null) would AttributeError
    # on the .get() calls below. Treat it like a malformed event: log and skip.
    if not isinstance(execution_input, dict):
        logger.warning(
            "Reaper: execution %s ended %s with non-object detail.input (type=%s); skipping.",
            execution_arn,
            status,
            type(execution_input).__name__,
        )
        return

    namespace_id = execution_input.get("namespaceId") or execution_input.get("namespace_id")
    source_id = execution_input.get("sourceId") or execution_input.get("doc_source_id")
    if not namespace_id or not source_id:
        logger.warning(
            "Reaper: execution %s ended %s but input lacks source identifiers (namespace=%r source=%r); skipping.",
            execution_arn,
            status,
            namespace_id,
            source_id,
        )
        return

    # sources-table key schema: PK=NS#{namespaceId}, SK=SRC#{sourceId}. The
    # trigger passes the bare sourceId (no DS# prefix) in the execution input.
    source_key = {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}

    # Raise a transient lookup failure so Lambda retries the event and then sends
    # it to the on-failure destination; swallowed, the source could stay active.
    try:
        item = _get_dao().get(source_key)
    except ClientError as exc:
        logger.exception(
            "Reaper: DynamoDB get failed for source %s (execution %s, %s): %s; requesting retry.",
            source_key,
            execution_arn,
            status,
            exc,
        )
        raise
    if not item:
        logger.info(
            "Reaper: source %s not found (already deleted?); no-op for execution %s (%s).",
            source_key,
            execution_arn,
            status,
        )
        return

    current_status = item.get("status")
    if current_status not in _RUN_STATUSES:
        logger.info(
            "Reaper: source %s is not in a run status (status=%s), no-op for execution %s (%s).",
            source_key,
            current_status,
            execution_arn,
            status,
        )
        return

    # EventBridge delivery can be delayed, and a run's task can still write
    # progress after its execution ended, so the event is matched to the source's
    # current run by run ID. Create and rescan write the ID on the source and in
    # the execution input.
    run_id = execution_input.get("runId") or execution_input.get("run_id")
    current_run_id = item.get("currentRunId")
    condition_names = {"#current_status": "status"}
    condition_values: dict[str, Any]
    if run_id:
        if run_id != current_run_id:
            logger.info(
                "Reaper: ignoring execution event %s (%s) of run %s; source %s is on run %s.",
                execution_arn,
                status,
                run_id,
                source_key,
                current_run_id,
            )
            return
        statuses = {f":run_status_{i}": s for i, s in enumerate(sorted(_RUN_STATUSES))}
        generation = execution_input.get("ingestion_generation")
        if isinstance(generation, int) and not isinstance(generation, bool):
            # A document run carries the full run fence: a stop records its
            # cancellation before it aborts the execution, and the run cleanup,
            # not this reaper, then ends the source. The fence also refuses a
            # superseded generation of the same run ID.
            condition = f"{RUN_FENCE_CONDITION} AND #current_status IN ({', '.join(statuses)})"
            condition_names.update(RUN_FENCE_NAMES)
            condition_values = {**run_fence_values(run_id, generation), **statuses}
        else:
            condition = f"#current_run = :run AND #current_status IN ({', '.join(statuses)})"
            condition_names["#current_run"] = "currentRunId"
            condition_values = {":run": run_id, **statuses}
    else:
        # An execution without a run ID (started before run IDs, or by a trigger
        # not yet updated while the API was) is matched by its scan job, when it
        # has one: an active status can belong to a newer re-scan that started
        # after this run failed. An execution with no scanJobSK is not fenced.
        scan_job_sk = str(execution_input.get("scanJobSK") or "")
        recorded_run = str(item.get(CURRENT_SCAN_JOB_FIELD) or "")
        if scan_job_sk and recorded_run > scan_job_sk:
            logger.info(
                "Reaper: source %s belongs to a newer scan run (%s) than execution %s (%s, scan job %s); no-op.",
                source_key,
                recorded_run,
                execution_arn,
                status,
                scan_job_sk,
            )
            return
        # shortcut: it is also matched by time, so a progress write after it ended
        # still makes it look stale. This branch can go once every such execution
        # has ended and its events are delivered.
        event_time = _parse_timestamp(event.get("time"))
        item_updated_at = item.get("updatedAt")
        item_updated_time = _parse_timestamp(item_updated_at)
        if event_time is not None and item_updated_time is not None and item_updated_time > event_time:
            logger.info(
                "Reaper: ignoring stale execution event %s (%s); source %s was updated later at %s.",
                execution_arn,
                status,
                source_key,
                item_updated_at,
            )
            return
        # Compares status (and updatedAt when present) so a completion written
        # since get() is not overwritten, and applies the scan-run fence so no
        # newer run has taken the source since the read above.
        fence = scan_run_fence(scan_job_sk)
        condition = f"{fence['condition']} AND #current_status = :expected_status"
        condition_names.update(fence.get("condition_names", {}))
        condition_values = {":expected_status": current_status, **fence.get("condition_values", {})}
        if item_updated_at is not None:
            condition += " AND #current_updated_at = :expected_updated_at"
            condition_names["#current_updated_at"] = "updatedAt"
            condition_values[":expected_updated_at"] = item_updated_at

    logger.warning(
        "Reaper: execution %s ended %s with source %s still active (status=%s); marking SCAN_FAILED.",
        execution_arn,
        status,
        source_key,
        current_status,
    )
    # Only a concurrent change or delete is a benign no-op; raise every other
    # write failure so Lambda retries it.
    try:
        _get_dao().update(
            key=source_key,
            update_fields={
                "status": SourceStatus.SCAN_FAILED,
                "lastScanAt": datetime.now(UTC).isoformat(),
                "errorMessage": (
                    f"Scan execution ended {status} with no terminal-status write; reaper marked SCAN_FAILED."
                ),
            },
            condition=condition,
            condition_names=condition_names,
            condition_values=condition_values,
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            logger.info(
                "Reaper: source %s changed or disappeared before the terminal update; no-op.",
                source_key,
            )
            return
        logger.exception(
            "Reaper: terminal update failed for source %s; requesting retry.",
            source_key,
        )
        raise
