# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Update Namespace Status handler — enforces lifecycle state machine."""

from __future__ import annotations

import json
import os
from typing import Any

from botocore.exceptions import ClientError
from coa_common.constants import validate_namespace_id
from coa_common.dao import DynamoDBDAO
from coa_common.language_tags import effective_namespace_language
from coa_common.response import api_response
from coa_control_plane_server.models.namespace_status import NamespaceStatus

from coa_control_plane.namespace.source_count import namespace_source_count

_ns_dao: DynamoDBDAO | None = None

# DELETING, DELETED and DELETE_FAILED are handled only by the DELETE endpoint
# and are never valid PATCH sources or targets here.
_VALID_TRANSITIONS: dict[str, set[str]] = {
    NamespaceStatus.ACTIVE: {NamespaceStatus.ARCHIVED},
    NamespaceStatus.ARCHIVED: {NamespaceStatus.ACTIVE},
}


def _get_ns_dao() -> DynamoDBDAO:
    global _ns_dao
    if _ns_dao is None:
        _ns_dao = DynamoDBDAO(os.environ["NAMESPACES_TABLE"], region=os.environ["AWS_REGION"])
    return _ns_dao


def _write_status(key: dict[str, str], read_status: str, new_status: str) -> tuple[dict[str, Any] | None, bool]:
    """Set new_status if the status is still the one read; return the record after, and whether this call wrote it."""
    dao = _get_ns_dao()
    try:
        dao.update(
            key=key,
            update_fields={"status": new_status},
            condition="#s = :expected",
            condition_names={"#s": "status"},
            condition_values={":expected": read_status},
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return dao.get(key, consistent_read=True), False
    return dao.get(key), True


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Handle PATCH /namespaces/{namespaceId}/status.

    Enforces the namespace lifecycle state machine. Returns 409 Conflict
    if the requested transition is not allowed from the current state.
    """
    path_params = event.get("pathParameters") or {}
    namespace_id = path_params.get("namespaceId", "")

    if not namespace_id:
        return api_response(400, {"message": "namespaceId is required"})
    try:
        validate_namespace_id(namespace_id)
    except ValueError as exc:
        return api_response(400, {"message": str(exc)})

    try:
        body = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"message": "Invalid JSON body"})

    if not isinstance(body, dict):
        return api_response(400, {"message": "Request body must be a JSON object"})

    new_status = body.get("status")
    if not new_status:
        return api_response(400, {"message": "status is required"})

    try:
        NamespaceStatus(new_status)
    except (ValueError, TypeError):
        valid = [s.value for s in NamespaceStatus]
        return api_response(400, {"message": f"Invalid status. Must be one of: {valid}"})

    item = _get_ns_dao().get({"PK": f"NS#{namespace_id}", "SK": "METADATA"})
    if not item:
        return api_response(404, {"message": "Namespace not found"})

    current_status = item.get("status")

    allowed = _VALID_TRANSITIONS.get(current_status, set()) if current_status is not None else set()
    if new_status not in allowed:
        return api_response(
            409,
            {"message": f"Cannot transition from {current_status} to {new_status}. Allowed: {sorted(allowed)}"},
        )

    updated, wrote = _write_status({"PK": f"NS#{namespace_id}", "SK": "METADATA"}, current_status, new_status)
    if not updated:
        return api_response(404, {"message": "Namespace not found"})
    # A duplicate request already made this change: answer as it did.
    if not wrote and updated.get("status") != new_status:
        return api_response(409, {"message": f"Namespace status changed from {current_status}; retry the request"})
    ns = {
        "namespaceId": updated.get("namespaceId"),
        "name": updated.get("name"),
        "displayName": updated.get("displayName"),
        "description": updated.get("description"),
        "owner": updated.get("owner"),
        "status": updated.get("status"),
        "language": effective_namespace_language(updated),
        "dataZoneProjectId": updated.get("dataZoneProjectId"),
        "sourceCount": namespace_source_count(updated),
        "createdAt": updated.get("createdAt"),
        "updatedAt": updated.get("updatedAt"),
        "athenaWorkgroupName": updated.get("athenaWorkgroupName"),
    }
    ns = {k: v for k, v in ns.items() if v is not None}

    return api_response(200, {"namespace": ns})
