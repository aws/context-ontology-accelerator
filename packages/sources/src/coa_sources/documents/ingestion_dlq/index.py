# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ingestion dead-letter handler.

Reads the document ingestion DLQ. A message lands there when the trigger never
admitted its run within the queue's receive budget, which leaves the source
``REGISTERED`` with no execution, a state the API can neither stop nor delete.

The first time a message arrives it is sent back to the ingestion queue once,
marked ``dlq_redrive_count=1``. The trigger re-sends the same body when it defers
for capacity, so the mark survives. The second time, the source is failed with a
conditional write: only while it is still ``REGISTERED`` with no execution, and
only for the run the message names, so an old message cannot fail a newer run.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from functools import cache
from typing import Any

import boto3
import structlog
from botocore.exceptions import ClientError
from coa_common.constants import CANCELLATION_STATE_NONE, RUN_FENCE_CONDITION, RUN_FENCE_NAMES
from coa_common.logging import setup_logging

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

_REDRIVE_DELAY_SECONDS = 60
_NOT_ADMITTED_ERROR = (
    "Document ingestion was not admitted after queue retries and one automatic redrive; retry the scan."
)


@cache
def _sqs() -> Any:
    return boto3.client("sqs")


@cache
def _ddb() -> Any:
    return boto3.client("dynamodb")


def _run_condition(body: dict) -> tuple[str, dict[str, str], dict[str, dict[str, str]]] | None:
    """The part of the failure condition that pins the message's run, or None if the run is malformed.

    A message from before run IDs existed carries neither field; it may fail only a
    source that has no run, which is the state the trigger would have adopted it from.
    """
    run_id = body.get("run_id")
    generation = body.get("ingestion_generation")
    if run_id is None and generation is None:
        return "attribute_not_exists(#run)", {}, {}
    if not isinstance(run_id, str) or not isinstance(generation, int) or isinstance(generation, bool):
        return None
    values = {":run": {"S": run_id}, ":generation": {"N": str(generation)}, ":none": {"S": CANCELLATION_STATE_NONE}}
    return RUN_FENCE_CONDITION, dict(RUN_FENCE_NAMES), values


def _redrive(body: dict) -> None:
    _sqs().send_message(
        QueueUrl=os.environ["DOC_INGESTION_QUEUE_URL"],
        MessageBody=json.dumps({**body, "dlq_redrive_count": 1}),
        DelaySeconds=_REDRIVE_DELAY_SECONDS,
    )


def _fail_source(body: dict, run_condition: tuple[str, dict[str, str], dict[str, dict[str, str]]]) -> bool:
    """Mark a never-started run ``SCAN_FAILED``; False when the source has moved on.

    ``currentRunId`` is removed, as the API does for a run it could not enqueue, so a
    stray duplicate delivery cannot register an execution on the failed source.
    """
    fence, fence_names, fence_values = run_condition
    try:
        _ddb().update_item(
            TableName=os.environ["SOURCES_TABLE"],
            Key={"PK": {"S": f"NS#{body['namespace_id']}"}, "SK": {"S": f"SRC#{body['doc_source_id']}"}},
            UpdateExpression="SET #status = :failed, #error = :error, #updated = :now REMOVE #run",
            # Literal SourceStatus values: the bundle has no control-plane models.
            # REGISTERED is the only status before an execution exists; the
            # SCANNING_* statuses are written by the execution itself.
            ConditionExpression=(
                f"attribute_exists(#pk) AND #status = :registered AND attribute_not_exists(#execution) AND {fence}"
            ),
            ExpressionAttributeNames={
                "#pk": "PK",
                "#status": "status",
                "#error": "errorMessage",
                "#updated": "updatedAt",
                "#execution": "currentExecutionArn",
                "#run": RUN_FENCE_NAMES["#run"],
                **fence_names,
            },
            ExpressionAttributeValues={
                ":failed": {"S": "SCAN_FAILED"},
                ":registered": {"S": "REGISTERED"},
                ":error": {"S": _NOT_ADMITTED_ERROR},
                ":now": {"S": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")},
                **fence_values,
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def handler(event: dict, context: object) -> None:
    """Redrive each dead-lettered ingestion message once, then fail its source (batchSize=1)."""
    for record in event.get("Records", []):
        message_id = record.get("messageId", "unknown")
        try:
            body = json.loads(record["body"])
        except (KeyError, TypeError, json.JSONDecodeError):
            logger.error("malformed_ingestion_dlq_message", message_id=message_id)
            continue
        if not isinstance(body, dict) or not all(
            isinstance(body.get(f), str) and body[f] for f in ("namespace_id", "doc_source_id")
        ):
            logger.error("malformed_ingestion_dlq_message", message_id=message_id, reason="missing source ids")
            continue
        ids = {
            "namespace_id": body["namespace_id"],
            "doc_source_id": body["doc_source_id"],
            "run_id": body.get("run_id"),
            "message_id": message_id,
        }
        run_condition = _run_condition(body)
        if run_condition is None:
            logger.error("malformed_ingestion_dlq_message", **ids, reason="malformed run identity")
            continue

        try:
            # Anything but an integer 0 counts as already redriven, so a message never loops.
            redrive_count = body.get("dlq_redrive_count", 0)
            if type(redrive_count) is int and redrive_count == 0:
                _redrive(body)
                logger.warning("ingestion_message_redriven", **ids, delay_seconds=_REDRIVE_DELAY_SECONDS)
                continue

            if _fail_source(body, run_condition):
                logger.warning("ingestion_not_admitted_source_failed", **ids)
            else:
                logger.info("ingestion_dlq_source_moved_on", **ids)
        except Exception:
            logger.exception("ingestion_dlq_recovery_failed", **ids)
            raise
