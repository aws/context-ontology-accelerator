# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which execution owns a namespace's deletion.

The delete API starts one uniquely named execution per request and records its
ARN as ``deletionExecutionArn`` in the same conditional write that sets
DELETING. The state machine's first state copies ``$$.Execution.Id`` to
``$.execution.arn``, so each step can tell whether the deletion it runs is the
one the record names. A record written before the ARN was recorded has none,
and any execution may act on it.
"""

from __future__ import annotations

from typing import Any

from coa_common.constants import NamespaceStatus
from coa_common.dao import DynamoDBDAO


def execution_arn(event: dict[str, Any]) -> str:
    """The ARN of the execution running this step, or "" for one started before it was passed."""
    return (event.get("execution") or {}).get("arn", "")


def owned_deleting_record(dao: DynamoDBDAO, event: dict[str, Any]) -> dict[str, Any] | None:
    """Read the namespace record; raise unless it is DELETING and owned by this execution.

    Returns None when the record is gone, so each step keeps its own answer to that.
    """
    namespace_id = event["namespaceId"]
    record = dao.get({"PK": f"NS#{namespace_id}", "SK": "METADATA"}, consistent_read=True)
    if record is None:
        return None
    if record.get("status") != NamespaceStatus.DELETING:
        # The delete API starts the execution just before it writes DELETING; the step's retry covers that window.
        raise RuntimeError(f"namespace {namespace_id} is {record.get('status')}, not DELETING")
    owner = record.get("deletionExecutionArn")
    if owner and owner != execution_arn(event):
        raise RuntimeError(f"namespace {namespace_id} is being deleted by another execution")
    return record
