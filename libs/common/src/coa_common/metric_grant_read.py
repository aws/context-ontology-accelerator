# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The caller's ``allowedMetrics`` grant on one namespace, the read every surface applies.

The read fails closed: a missing caller, a failed read or an unreadable grant raises, and never means unrestricted.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

import structlog

from coa_common.aws_config import sync_boto_config
from coa_common.config import resolve_region
from coa_common.dao import DynamoDBDAO
from coa_common.data_restrictions import namespace_restrictions, read_principal_grants
from coa_common.principal_keys import authorizer_groups, build_principal_keys

logger = structlog.get_logger(__name__)


class NoCallerIdentityError(Exception):
    """The authorizer context names no user, so there is no grant to read."""


class GrantReadError(Exception):
    """The grant could not be read, or what was read cannot be trusted."""


def grant_table() -> str:
    """The grant table's name (``RRM_TABLE_NAME``), read on each call; empty when unset."""
    return os.environ.get("RRM_TABLE_NAME", "")


def allowed_metrics(authorizer: Mapping[str, Any], namespace: str) -> frozenset[str] | None:
    """The metrics the caller may read on ``namespace``; None when no grant restricts them.

    Raises ``NoCallerIdentityError`` or ``GrantReadError`` rather than return unrestricted.
    """
    return metrics_of(caller_grants(authorizer, namespace), namespace)


def caller_grants(authorizer: Mapping[str, Any], namespace: str) -> list[dict[str, Any]]:
    """Every grant item of the caller of ``authorizer`` (all principal keys, all pages); ``allowedMetrics`` readable.

    Raises:
        NoCallerIdentityError: the context names no user.
        GrantReadError: the read failed or returned an ``allowedMetrics`` the merge cannot read.
    """
    keys = principal_keys(authorizer)
    if not keys:
        raise NoCallerIdentityError("the authorizer context names no user")
    table = grant_table()
    try:
        if not table:
            raise RuntimeError("RRM_TABLE_NAME is not configured")
        items = read_principal_grants(_dao(table), keys)
        _require_readable_lists(items, namespace)
    except Exception as exc:
        logger.exception("metric_grant_read_failed", namespace=namespace)
        raise GrantReadError(type(exc).__name__) from None
    return items


def metrics_of(items: list[dict[str, Any]], namespace: str) -> frozenset[str] | None:
    """The metrics ``items`` (``caller_grants``) let their holder read on ``namespace``; None when none restricts."""
    restrictions = namespace_restrictions(items, namespace)
    if restrictions is None or restrictions.allowed_metrics is None:
        return None
    return frozenset(restrictions.allowed_metrics)


def _require_readable_lists(items: list[dict[str, Any]], namespace: str) -> None:
    """Refuse a namespace grant whose ``allowedMetrics`` is present but not a list of names.

    A string, String Set or map would read as undeclared and leave the caller unrestricted.
    None is how the grant writer omits the field.
    """
    for item in items:
        value = item.get("allowedMetrics")
        if item.get("resourceId") != namespace or value is None:
            continue
        if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
            raise TypeError(f"allowedMetrics on {namespace} is a {type(value).__name__}, not a list of names")


def principal_keys(authorizer: Mapping[str, Any]) -> list[str]:
    """Every PrincipalIndex key the caller's identity names; empty when the context names no user.

    Grants may be written under any of these identifiers, so each one present is a key: missing one would miss
    the grant that restricts.
    """
    user_ids = [str(authorizer.get(k) or "") for k in ("sub", "userId")]
    email = str(authorizer.get("email") or "")
    if not (any(user_ids) or email):
        return []
    try:
        groups = authorizer_groups(authorizer)
    except (ValueError, RecursionError):
        raise NoCallerIdentityError("caller group identity is ambiguous") from None
    keys = build_principal_keys(user_id=user_ids[0], email=email, groups=groups)
    extra = build_principal_keys(user_id=user_ids[1], email="", groups=[])
    return keys + [k for k in extra if k not in keys]


@lru_cache(maxsize=4)
def _dao(table: str) -> DynamoDBDAO:
    # The grant read is on the synchronous request path: the fail-fast profile, as serve's role resolver uses.
    return DynamoDBDAO(table, region=resolve_region(), config=sync_boto_config())
