# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ingestion Trigger Lambda.

Reads SQS messages and starts a Step Functions execution for each one.
Malformed messages are dropped (logged and deleted from the queue).
Transient AWS errors are re-raised so SQS retries the message.

Each message names one ingestion run (``run_id`` + ``ingestion_generation``,
allocated by create or rescan). The
execution is started with ``name = run_id``, so a redelivered message cannot
start a second execution for the same run, and its ARN is registered on the
source only while the source still owns that run. If the run was superseded
before registration, the execution this invocation started is stopped.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Literal

import boto3
import structlog
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError
from coa_common.config import resolve_region
from coa_common.constants import (
    CANCELLATION_STATE_NONE,
    DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR,
    DOC_INGESTION_SEMAPHORE_PK,
    DOC_INGESTION_SEMAPHORE_SK,
    DOC_INGESTION_SLOT_ACQUIRED_AT_PREFIX,
    EXTRACTION_DEFAULTS,
    RUN_FENCE_CONDITION,
    RUN_FENCE_NAMES,
)
from coa_common.dao import DynamoDBDAO
from coa_common.language_tags import LanguageTagError, canonicalize_language_tag, effective_namespace_language
from coa_common.logging import setup_logging

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

sfn_client = boto3.client("stepfunctions")
ddb_client = boto3.client("dynamodb")
sqs_client = boto3.client("sqs")

_STATE_MACHINE_ARN = os.environ["STATE_MACHINE_ARN"]
_SOURCES_TABLE = os.environ["SOURCES_TABLE"]
_BEDROCK_MODEL_ARN = os.environ.get("BEDROCK_MODEL_ARN", "")
_NAMESPACES_TABLE = os.environ.get("NAMESPACES_TABLE", "")
_INGESTION_QUEUE_URL = os.environ["INGESTION_QUEUE_URL"]
_MAX_ACTIVE_EXECUTIONS = int(os.environ.get("MAX_ACTIVE_EXECUTIONS", "2"))
_ADMISSION_RETRY_DELAY_SECONDS = int(os.environ.get("ADMISSION_RETRY_DELAY_SECONDS", "60"))
if _MAX_ACTIVE_EXECUTIONS <= 0:
    raise ValueError("MAX_ACTIVE_EXECUTIONS must be a positive integer")
if not 0 <= _ADMISSION_RETRY_DELAY_SECONDS <= 900:
    raise ValueError("ADMISSION_RETRY_DELAY_SECONDS must be between 0 and 900")

_REQUIRED_FIELDS = ("namespace_id", "doc_source_id")
_SEMAPHORE_KEY = {
    "PK": DOC_INGESTION_SEMAPHORE_PK,
    "SK": DOC_INGESTION_SEMAPHORE_SK,
}

_semaphore_table = None

# A slot is taken before StartExecution, so its execution briefly does not exist.
# Reconciliation releases such a slot only after this age, well past the
# trigger's 30-second timeout within which the taker calls StartExecution.
_ORPHAN_SLOT_GRACE_SECONDS = 300

# Merge static defaults with the runtime Bedrock model ARN.
_EXTRACTION_DEFAULTS = {
    **EXTRACTION_DEFAULTS,
    "bedrock_model_arn": _BEDROCK_MODEL_ARN,
}


def _stringify_config_value(v: object) -> object:
    """Coerce an extraction_config value to its SFN container-override string form.

    Step Functions container-override JsonPath cannot inline a JSON object or
    array and ECS env-var values must be strings, so: bools -> lower-case
    ``"true"``/``"false"``, lists -> JSON (``preferred_entity_classifications``
    and ``preferred_topics``; the container json.loads them back at boot),
    ints -> ``str``, whole-number floats -> their integer string. Anything
    already a string (or an unexpected type) passes through unchanged.

    Floats reach here on the rescan path, where the Smithy ``ExtractionConfig``
    model types ``chunkSize``/``chunkOverlap`` as numbers (``0`` becomes ``0.0``);
    ``"0.0"`` would break the container's ``int(os.environ[...])``, so
    whole-number floats are rendered without the fractional part.

    NOTE: bool is checked before int because ``isinstance(True, int)`` is True.
    """
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, list):
        return json.dumps(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else str(v)
    return v


def _legacy_namespace_language(namespace_id: str, message_id: str) -> str:
    """Resolve the language for a message enqueued before the API snapshotted it.

    Reads the namespace item once. A legacy item without the attribute is
    ``en``. A missing item or an unsupported stored value yields ``""``, which
    the KG-build task rejects (SCAN_FAILED) rather than defaulting to English.
    A read error propagates so SQS retries the message.
    """
    if not _NAMESPACES_TABLE:
        logger.error("namespace_language_unresolvable", reason="NAMESPACES_TABLE not set", message_id=message_id)
        return ""
    item = DynamoDBDAO(_NAMESPACES_TABLE, region=resolve_region()).get({"PK": f"NS#{namespace_id}", "SK": "METADATA"})
    if not item:
        logger.error("namespace_language_unresolvable", reason="namespace not found", message_id=message_id)
        return ""
    try:
        language = canonicalize_language_tag(effective_namespace_language(item))
    except LanguageTagError:
        logger.error("namespace_language_unresolvable", reason="invalid stored language", message_id=message_id)
        return ""
    logger.info("namespace_language_resolved", language_source="legacy_resolve", language=language)
    return language


def _source_key(body: dict) -> dict:
    return {
        "PK": {"S": f"NS#{body['namespace_id']}"},
        "SK": {"S": f"SRC#{body['doc_source_id']}"},
    }


def _is_canonical_uuid(value: object) -> bool:
    """True for a lower-case hyphenated UUID, the only form a run ID takes.

    The run ID becomes the execution name and a staging-prefix segment, so
    anything else is refused rather than passed on.
    """
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _adopt_legacy_run(body: dict, message_id: str) -> tuple[str, int] | None:
    """Give a message queued before run IDs existed a run, if the source has none.

    The run ID is a UUIDv5 of the SQS message ID, so a redelivery after a crash
    adopts the same run. Adoption is one conditional update and succeeds only
    while the source is a ``REGISTERED`` document source with no other run (or
    with this same run, on redelivery). A source that has moved on since the
    message was queued has superseded it, and the message is dropped.
    """
    candidate = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{body['namespace_id']}:{body['doc_source_id']}:{message_id}"))
    try:
        ddb_client.update_item(
            TableName=_SOURCES_TABLE,
            Key=_source_key(body),
            # if_not_exists: a redelivery must not clear a cancellation recorded
            # after the first adoption.
            UpdateExpression="SET #run = :run, #generation = :one, #cancel = if_not_exists(#cancel, :none)",
            ConditionExpression=(
                "attribute_exists(#pk) AND #source_type = :documents AND #status = :registered "
                "AND ((attribute_not_exists(#run) AND attribute_not_exists(#generation)) "
                "OR (#run = :run AND #generation = :one))"
            ),
            ExpressionAttributeNames={
                "#pk": "PK",
                "#source_type": "sourceType",
                "#status": "status",
                **RUN_FENCE_NAMES,
            },
            # Literal SourceType.DOCUMENTS and SourceStatus.REGISTERED: the
            # trigger bundle ships only this package and coa_common, not the
            # generated control-plane models that define those enums.
            ExpressionAttributeValues={
                ":documents": {"S": "DOCUMENTS"},
                ":registered": {"S": "REGISTERED"},
                ":run": {"S": candidate},
                ":one": {"N": "1"},
                ":none": {"S": CANCELLATION_STATE_NONE},
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            logger.info(
                "legacy_message_superseded",
                namespace_id=body["namespace_id"],
                doc_source_id=body["doc_source_id"],
                message_id=message_id,
            )
            return None
        raise
    logger.info(
        "legacy_message_adopted",
        namespace_id=body["namespace_id"],
        doc_source_id=body["doc_source_id"],
        run_id=candidate,
        generation=1,
        message_id=message_id,
    )
    return candidate, 1


def _resolve_run(body: dict, message_id: str) -> tuple[str, int] | None:
    """Return the message's ``(run_id, generation)``, adopting one for a legacy message."""
    run_id = body.get("run_id")
    generation = body.get("ingestion_generation")
    if run_id is None and generation is None:
        return _adopt_legacy_run(body, message_id)
    # The isinstance checks come first so the type checker sees ``str`` and ``int``.
    if (
        not isinstance(run_id, str)
        or not _is_canonical_uuid(run_id)
        or not isinstance(generation, int)
        or isinstance(generation, bool)
        or generation < 1
    ):
        logger.error("malformed_run_identity", message_id=message_id)
        return None
    return run_id, generation


def _register_execution(body: dict, run_id: str, generation: int, execution_arn: str) -> bool:
    """Store the exact execution ARN on the source, under the run fence.

    Returns False when the source no longer owns this run (superseded, stopped or
    deleted); other errors propagate so SQS retries the message.
    """
    try:
        ddb_client.update_item(
            TableName=_SOURCES_TABLE,
            Key=_source_key(body),
            UpdateExpression="SET #execution = :execution",
            ConditionExpression=RUN_FENCE_CONDITION,
            ExpressionAttributeNames={**RUN_FENCE_NAMES, "#execution": "currentExecutionArn"},
            ExpressionAttributeValues={
                ":run": {"S": run_id},
                ":generation": {"N": str(generation)},
                ":none": {"S": CANCELLATION_STATE_NONE},
                ":execution": {"S": execution_arn},
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def _stop_superseded_execution(execution_arn: str, run_id: str, generation: int) -> None:
    """Stop an execution whose run lost the source before its ARN was registered.

    An execution that has already ended or never existed counts as stopped.
    Any other failure propagates, so SQS redelivers and the stop is retried.
    """
    try:
        sfn_client.stop_execution(
            executionArn=execution_arn,
            error="RunSuperseded",
            cause=f"Ingestion run {run_id} generation {generation} no longer owns its source",
        )
    except ClientError as exc:
        error = exc.response.get("Error", {})
        message = str(error.get("Message", "")).lower()
        if error.get("Code") == "ExecutionDoesNotExist" or (
            error.get("Code") == "ValidationException" and "not running" in message
        ):
            return
        raise


def _execution_name(doc_source_id: str, run_id: str) -> str:
    """Return the Step Functions execution name of one ingestion run.

    Named after the source, so an execution can be told apart by source, and
    after the run, so every delivery of the run (an SQS redelivery or a
    capacity-deferred copy) addresses the same execution and a run never has
    two. Source IDs are UUIDs, so the 75-character name stays under Step
    Functions' 80-character limit.
    """
    return f"ingest-{doc_source_id}-{uuid.UUID(run_id).hex}"


def _get_semaphore_table():
    """Return the shared DynamoDB resource table, initialized once per runtime."""
    global _semaphore_table
    if _semaphore_table is None:
        _semaphore_table = boto3.resource("dynamodb").Table(_SOURCES_TABLE)
    return _semaphore_table


def _slot_acquired_attr(execution_name: str) -> str:
    """Name of the semaphore-item attribute that records when a slot was taken."""
    return f"{DOC_INGESTION_SLOT_ACQUIRED_AT_PREFIX}{execution_name}"


def _acquire_execution_slot(execution_name: str) -> Literal["acquired", "held", "full"]:
    """Atomically add one execution to the bounded active-execution set.

    The same update records when the slot was taken, so reconciliation can tell
    a slot whose execution has not started yet from one that leaked.

    ``held`` means an earlier delivery of the same SQS message already acquired
    the slot. The caller still retries ``StartExecution``: Standard workflows are
    idempotent for the same running name and input, which closes the crash window
    between this update and the API call.
    """
    table = _get_semaphore_table()
    active = DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR
    capacity_available = Attr(active).not_exists() | Attr(active).size().lt(_MAX_ACTIVE_EXECUTIONS)
    execution_absent = Attr(active).not_exists() | ~Attr(active).contains(execution_name)
    for attempt in range(2):
        try:
            table.update_item(
                Key=_SEMAPHORE_KEY,
                UpdateExpression="ADD #active :execution_set SET #acquired = :now",
                ConditionExpression=capacity_available & execution_absent,
                ExpressionAttributeNames={"#active": active, "#acquired": _slot_acquired_attr(execution_name)},
                ExpressionAttributeValues={":execution_set": {execution_name}, ":now": int(time.time())},
            )
            return "acquired"
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

        # Strongly consistent, to tell a duplicate delivery from a full pool. A
        # racing release can cause one needless deferral, never an over-admission.
        item = table.get_item(Key=_SEMAPHORE_KEY, ConsistentRead=True).get("Item", {})
        active_executions = item.get(active)
        if isinstance(active_executions, set):
            if execution_name in active_executions:
                return "held"
            if attempt == 0 and _prune_terminal_slots(active_executions, item):
                continue
        return "full"
    return "full"


def _release_execution_slot(execution_name: str) -> bool:
    """Remove a slot acquired by this invocation; duplicate release is a no-op."""
    table = _get_semaphore_table()
    active = DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR
    try:
        table.update_item(
            Key=_SEMAPHORE_KEY,
            UpdateExpression="DELETE #active :execution_set REMOVE #acquired",
            ConditionExpression=Attr(active).contains(execution_name),
            ExpressionAttributeNames={"#active": active, "#acquired": _slot_acquired_attr(execution_name)},
            ExpressionAttributeValues={":execution_set": {execution_name}},
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def _execution_arn(execution_name: str) -> str:
    """Build the execution ARN corresponding to this unqualified state machine."""
    execution_prefix = _STATE_MACHINE_ARN.replace(":stateMachine:", ":execution:", 1)
    return f"{execution_prefix}:{execution_name}"


_TERMINAL_EXECUTION_STATUSES = frozenset({"SUCCEEDED", "FAILED", "TIMED_OUT", "ABORTED"})


def _execution_has_ended(execution_name: str) -> bool:
    """True only when the named execution exists and is in a terminal state.

    Decides whether a freshly acquired slot for an already-existing execution is
    safe to release. A running execution's terminal event will release the slot,
    so a running one (or an uncertain describe) returns False and keeps the slot;
    the trigger's reconciliation reclaims a genuinely orphaned slot later. This
    is what stops a concurrent sibling delivery -- which acquired the slot while
    another delivery, finding it held, started the execution -- from releasing
    the slot out from under a running execution and admitting one over the cap.
    """
    try:
        status = sfn_client.describe_execution(executionArn=_execution_arn(execution_name)).get("status")
    except ClientError:
        return False
    return status in _TERMINAL_EXECUTION_STATUSES


def _slot_age_seconds(item: dict[str, Any], execution_name: str) -> float | None:
    """Seconds since the slot was taken, or ``None`` when no time was recorded.

    Slots taken before the time was recorded have none, and are treated as old.
    The no-early-release guarantee therefore holds from one trigger timeout after
    the deploy that started recording the time.
    """
    acquired_at = item.get(_slot_acquired_attr(execution_name))
    if acquired_at is None:
        return None
    try:
        return time.time() - float(acquired_at)
    except (TypeError, ValueError):
        return None


def _prune_terminal_slots(active_executions: set[str], item: dict[str, Any]) -> bool:
    """Remove leaked slots after a terminal EventBridge delivery was missed.

    EventBridge normally releases every terminal execution through the reaper,
    but its retry window is finite. Without this capacity-time reconciliation,
    enough permanently missed deliveries would block ingestion forever.

    A slot whose execution does not exist is released only once it is older than
    ``_ORPHAN_SLOT_GRACE_SECONDS``: a younger one may belong to an invocation that
    has taken it and not yet called ``StartExecution``, and releasing it would let
    this invocation take its place while that one goes on to start, one more
    execution than the cap.
    """
    terminal_statuses = {"SUCCEEDED", "FAILED", "TIMED_OUT", "ABORTED"}
    terminal_found = False
    for execution_name in active_executions:
        try:
            response = sfn_client.describe_execution(
                executionArn=_execution_arn(execution_name),
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code == "ExecutionDoesNotExist":
                age = _slot_age_seconds(item, execution_name)
                if age is not None and age < _ORPHAN_SLOT_GRACE_SECONDS:
                    logger.info(
                        "ingestion_slot_not_started_yet",
                        execution_name=execution_name,
                        slot_age_seconds=round(age),
                    )
                    continue
                terminal_found = True
                _release_execution_slot(execution_name)
            else:
                # Reconciliation is a safety net, not a reason to drop or fail
                # the waiting message. Leave the uncertain slot in place and
                # defer; a later delivery can try again.
                logger.warning(
                    "ingestion_slot_reconciliation_failed",
                    execution_name=execution_name,
                    error_code=code,
                )
            continue

        if response.get("status") in terminal_statuses:
            terminal_found = True
            _release_execution_slot(execution_name)
    return terminal_found


def _defer_until_capacity(body: dict) -> None:
    """Re-enqueue without consuming the original message's DLQ receive budget.

    The body carries the run, so the returning copy addresses the same execution.
    """
    sqs_client.send_message(
        QueueUrl=_INGESTION_QUEUE_URL,
        MessageBody=json.dumps(body),
        DelaySeconds=_ADMISSION_RETRY_DELAY_SECONDS,
    )


def handler(event: dict, context: object) -> None:
    """Lambda entry-point — process one SQS record per invocation (batchSize=1)."""
    for record in event["Records"]:
        message_id: str = record.get("messageId", "unknown")
        execution_name = ""
        slot_acquired = False
        try:
            body = json.loads(record["body"])

            missing = [f for f in _REQUIRED_FIELDS if f not in body]
            if missing:
                logger.error("malformed_sqs_message", missing_fields=missing, message_id=message_id)
                continue

            run = _resolve_run(body, message_id)
            if run is None:
                continue
            run_id, generation = run
            body["run_id"] = run_id
            body["ingestion_generation"] = generation

            body["extraction_config"] = {
                **_EXTRACTION_DEFAULTS,
                **{k: v for k, v in body.get("extraction_config", {}).items() if v is not None},
            }
            ec = body["extraction_config"]
            # Flatten the nested ontologyGuide into two scalar keys the flat
            # SFN→ECS env pipeline carries: a Step Functions container-override
            # JsonPath resolves a scalar leaf but FAILS on an absent nested path,
            # so both are ALWAYS present (empty ONTOLOGY_S3_URI = no ontology
            # guidance). The stored DDB config keeps the nested ontologyGuide; this
            # flattening is only for the task's environment.
            ontology_guide = ec.pop("ontology_guide", None)
            if ontology_guide:
                ec["ontology_s3_uri"] = ontology_guide.get("ontology_s3_uri", "")
                ec["ontology_authority"] = ontology_guide.get("authority", "")
            else:
                # A copy deferred for capacity was flattened on its first
                # delivery and has no nested guide left; keep its flat keys.
                ec.setdefault("ontology_s3_uri", "")
                ec.setdefault("ontology_authority", "")
            # ECS container environment variable values must be strings, and
            # Step Functions container-override JsonPath cannot inline a JSON
            # object/array — see _stringify_config_value for the per-type rules.
            body["extraction_config"] = {k: _stringify_config_value(v) for k, v in ec.items()}
            # Namespace-language snapshot the API resolved when it enqueued the
            # job, forwarded as-is (the KG-build task rejects an invalid one).
            # A message from before the snapshot existed resolves it once here.
            # Always present so the state machine's JsonPath.stringAt cannot fail.
            if "namespace_language" in body:
                body["namespace_language"] = str(body["namespace_language"] or "")
            else:
                body["namespace_language"] = _legacy_namespace_language(body["namespace_id"], message_id)

            # The preprocessing task reads the prefixes from one env var, and Step
            # Functions cannot join an array, so join it here. Empty stays empty.
            body["s3_prefixes_csv"] = ",".join(body.get("s3_prefixes") or [])

            # Always present so the state machine can read them; "" means the
            # platform bucket. A dropped bucket ARN would ingest the wrong bucket.
            body["source_bucket_arn_str"] = body.get("source_bucket_arn") or ""
            body["role_arn_str"] = body.get("role_arn") or ""

            execution_name = _execution_name(body["doc_source_id"], run_id)
            admission = _acquire_execution_slot(execution_name)
            if admission == "full":
                logger.info(
                    "ingestion_capacity_full",
                    namespace_id=body["namespace_id"],
                    doc_source_id=body["doc_source_id"],
                    message_id=message_id,
                    execution_name=execution_name,
                    max_active_executions=_MAX_ACTIVE_EXECUTIONS,
                    retry_delay_seconds=_ADMISSION_RETRY_DELAY_SECONDS,
                )
                _defer_until_capacity(body)
                continue
            slot_acquired = admission == "acquired"

            logger.info(
                "starting_execution",
                namespace_id=body["namespace_id"],
                doc_source_id=body["doc_source_id"],
                run_id=run_id,
                generation=generation,
                message_id=message_id,
                execution_name=execution_name,
            )
            try:
                execution_arn = sfn_client.start_execution(
                    stateMachineArn=_STATE_MACHINE_ARN,
                    name=execution_name,
                    input=json.dumps(body),
                )["executionArn"]
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ExecutionAlreadyExists":
                    raise
                # Redelivery or concurrent sibling: reuse the ARN; release a
                # freshly acquired slot only if that execution has already ended
                # (see _execution_has_ended).
                if slot_acquired and _execution_has_ended(execution_name):
                    _release_execution_slot(execution_name)
                logger.info(
                    "execution_already_started",
                    run_id=run_id,
                    generation=generation,
                    message_id=message_id,
                    execution_name=execution_name,
                )
                execution_arn = _execution_arn(execution_name)
            # The execution exists, so its terminal event releases the slot; a
            # later failure here must not release it as well.
            slot_acquired = False

            if not _register_execution(body, run_id, generation, execution_arn):
                logger.warning(
                    "fenced_write_rejected",
                    writer="ingestion_trigger",
                    run_id=run_id,
                    generation=generation,
                    message_id=message_id,
                )
                _stop_superseded_execution(execution_arn, run_id, generation)

        except (json.JSONDecodeError, KeyError) as exc:
            logger.error("malformed_message_body", message_id=message_id, error=str(exc))

        except ClientError:
            # A returned AWS service error means StartExecution did not enter the
            # ambiguous network-failure window. Release only a slot acquired by
            # this delivery; a pre-existing slot may belong to a running execution.
            if slot_acquired:
                _release_execution_slot(execution_name)
            logger.exception("transient_aws_error", message_id=message_id)
            raise

        except Exception:
            # Do not release after an untyped transport failure: StartExecution
            # may have succeeded before the response was lost. SQS redelivery
            # retries the same name/input and the terminal event owns release.
            logger.exception("unexpected_error", message_id=message_id)
            raise
