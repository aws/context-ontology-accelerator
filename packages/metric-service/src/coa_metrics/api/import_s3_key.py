# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared validation for namespace-scoped OSI import object keys.

An upload key is ``{namespace}/imports/u-{owner}/{uploadId}/{filename}``, where ``owner`` is a digest of the
namespace and the caller GetOsiUploadUrl minted it for. An import route reads only its own caller's uploads, and
never the service's own files under the prefix (``jobs/``, ``checkpoints/``). Queue messages keep the namespace
prefix check: their key is the job's, which may be a file the service staged.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, TypeGuard

from coa_common.response import UNKNOWN_CALLER, get_caller_identity

IMPORT_S3_KEY_SCOPE_ERROR = "s3Key must be a key that GetOsiUploadUrl returned to you for this namespace"
_UPLOAD_ID_AND_NAME = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/[^/]+")


def is_immutable_version(value: object) -> TypeGuard[str]:
    """S3's ``null`` version can be overwritten when bucket versioning is suspended."""
    return isinstance(value, str) and bool(value.strip()) and value != "null"


def is_import_s3_key_for_namespace(value: object, namespace_id: str) -> TypeGuard[str]:
    """Return whether an opaque S3 key is under the namespace import prefix."""
    return bool(namespace_id) and isinstance(value, str) and value.startswith(f"{namespace_id}/imports/")


def upload_owner(event: dict[str, Any]) -> str:
    """The identity an upload key is bound to: the caller COA records, else the authorizer's subject; "" if none."""
    caller = get_caller_identity(event)
    if caller != UNKNOWN_CALLER:
        return caller
    return str(((event.get("requestContext") or {}).get("authorizer") or {}).get("sub") or "")


def _owner_prefix(namespace_id: str, caller: str) -> str:
    owner = hashlib.sha256(f"{namespace_id}\n{caller}".encode()).hexdigest()[:32]
    return f"{namespace_id}/imports/u-{owner}/"


def upload_key(namespace_id: str, caller: str, upload_id: str, filename: str) -> str:
    """The key GetOsiUploadUrl mints for ``caller``'s upload of ``filename`` into ``namespace_id``."""
    return f"{_owner_prefix(namespace_id, caller)}{upload_id}/{filename}"


def is_callers_upload(value: object, namespace_id: str, caller: str) -> TypeGuard[str]:
    """Whether ``value`` is a key GetOsiUploadUrl could have minted for ``caller`` in ``namespace_id``."""
    prefix = _owner_prefix(namespace_id, caller)
    return (
        bool(caller)
        and is_import_s3_key_for_namespace(value, namespace_id)
        and value.startswith(prefix)
        and _UPLOAD_ID_AND_NAME.fullmatch(value, len(prefix)) is not None
    )
