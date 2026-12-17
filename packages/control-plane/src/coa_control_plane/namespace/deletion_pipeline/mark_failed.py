# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deletion pipeline step: mark namespace as DELETE_FAILED.

Invoked from the Step Functions ``Catch`` on any unrecoverable step failure
(after retries are exhausted). Sets the namespace status to DELETE_FAILED so
the client can retry deletion — the DELETE endpoint accepts DELETE_FAILED
as a valid starting state and re-runs the whole pipeline (idempotent: every
step here tolerates re-running against already-partially-deleted resources,
e.g. "source not found" on a repeat delete is treated as success).
"""

from __future__ import annotations

import os
from typing import Any

import structlog
from botocore.exceptions import ClientError
from coa_common.constants import NamespaceStatus
from coa_common.dao import DynamoDBDAO

from coa_control_plane.namespace.deletion_pipeline.ownership import execution_arn

logger = structlog.get_logger(__name__)

_ns_dao: DynamoDBDAO | None = None


def _get_ns_dao() -> DynamoDBDAO:
    global _ns_dao  # noqa: PLW0603
    if _ns_dao is None:
        _ns_dao = DynamoDBDAO(os.environ["NAMESPACES_TABLE"], region=os.environ["AWS_REGION"])
    return _ns_dao


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Step Functions task: set namespace status to DELETE_FAILED if this execution still owns its DELETING.

    Input: {"namespaceId": str, "execution": {"arn": str}, "error": <Step Functions error info>}
    Output: {"namespaceId": str, "status": "DELETE_FAILED" | None}
    """
    namespace_id = event["namespaceId"]
    error = event.get("error")

    try:
        _get_ns_dao().update(
            key={"PK": f"NS#{namespace_id}", "SK": "METADATA"},
            update_fields={"status": NamespaceStatus.DELETE_FAILED},
            condition="#s = :deleting AND (#e = :me OR attribute_not_exists(#e))",
            condition_names={"#s": "status", "#e": "deletionExecutionArn"},
            condition_values={":deleting": NamespaceStatus.DELETING, ":me": execution_arn(event)},
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        # This execution no longer owns the deletion, so its failure is not the namespace's.
        logger.warning("namespace_deletion_failed_status_left_unchanged", namespace_id=namespace_id, error=error)
        return {"namespaceId": namespace_id, "status": None}

    logger.error("namespace_deletion_failed", namespace_id=namespace_id, error=error)
    return {"namespaceId": namespace_id, "status": NamespaceStatus.DELETE_FAILED}
