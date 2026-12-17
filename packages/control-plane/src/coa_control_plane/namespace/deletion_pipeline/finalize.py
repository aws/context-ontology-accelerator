# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deletion pipeline step: finalize namespace deletion.

Atomically deletes the namespace DDB record + name reservation. This is the
terminal, must-succeed step.
"""

from __future__ import annotations

import os
from typing import Any

import structlog
from coa_common.dao import DynamoDBDAO

from coa_control_plane.namespace.cleanup import delete_namespace_records
from coa_control_plane.namespace.deletion_pipeline.ownership import execution_arn, owned_deleting_record

logger = structlog.get_logger(__name__)

_ns_dao: DynamoDBDAO | None = None


def _get_ns_dao() -> DynamoDBDAO:
    global _ns_dao  # noqa: PLW0603
    if _ns_dao is None:
        _ns_dao = DynamoDBDAO(os.environ["NAMESPACES_TABLE"], region=os.environ["AWS_REGION"])
    return _ns_dao


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Step Functions task: delete the namespace record + name reservation.

    Input: {"namespaceId": str, "namespaceName": str | None, "execution": {"arn": str}}
    Output: {"namespaceId": str, "status": "DELETED"}

    Raises unless the record is DELETING for this execution. A record already
    gone is deleted again, which is a no-op. The delete itself is conditioned on
    the same rule, so a change between the read and the delete cancels it.
    """
    namespace_id = event["namespaceId"]
    namespace_name = event.get("namespaceName")

    owned_deleting_record(_get_ns_dao(), event)
    delete_namespace_records(namespace_id, namespace_name, execution_arn(event))

    logger.info("namespace_deletion_finalized", namespace_id=namespace_id)
    return {"namespaceId": namespace_id, "status": "DELETED"}
