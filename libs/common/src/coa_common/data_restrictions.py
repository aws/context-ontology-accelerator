# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A principal's grants and their effective data restrictions in one namespace, read the same way on every layer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import structlog

from .dao import QueryParams

logger = structlog.get_logger(__name__)


class _GrantDAO(Protocol):
    def query_all(self, params: QueryParams) -> list[dict[str, Any]]: ...


@dataclass
class Restrictions:
    """Effective data restrictions for one principal in one namespace."""

    table_allowlist: list[str] | None = None
    column_denylist: dict[str, list[str]] | None = None
    allowed_metrics: list[str] | None = None


def read_principal_grants(dao: _GrantDAO, principal_keys: list[str]) -> list[dict[str, Any]]:
    """Every ResourceRoleMappings item of the principal, all pages; a partial read is never returned.

    Later pages hold restrictions, and a subset of grants reads more permissive, so a failure re-raises.
    """
    items: list[dict[str, Any]] = []
    for pk in principal_keys:
        try:
            items.extend(
                dao.query_all(
                    QueryParams(
                        key_condition="#pk = :pk",
                        expression_values={":pk": pk},
                        expression_names={"#pk": "principalKey"},
                        index_name="PrincipalIndex",
                    )
                )
            )
        except Exception:
            logger.exception("role_resolve_query_failed", principal_key=pk)
            raise
    return items


class UnreadableGrantError(TypeError):
    """A restriction the merge can't read would silently read as no restriction."""


def _names(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(name, str) for name in value)


def require_readable(items: list[dict[str, Any]], namespace: str) -> None:
    """Refuse a grant on ``namespace`` whose restrictions are present but not lists the merge reads.

    A DynamoDB String Set reads back as a set, which the merge skips as "not declared", leaving the holder
    unrestricted. ``None`` is an omitted field.
    """
    for item in items:
        if item.get("resourceId") != namespace:
            continue
        for field in ("allowedMetrics", "tableAllowlist"):
            value = item.get(field)
            if value is not None and not _names(value):
                raise UnreadableGrantError(f"{field} on {namespace} is a {type(value).__name__}, not a list of names")
        denylist = item.get("columnDenylist")
        if denylist is not None and not (isinstance(denylist, dict) and all(map(_names, denylist.values()))):
            raise UnreadableGrantError(f"columnDenylist on {namespace} is not a map of tables to lists of columns")


def namespace_restrictions(items: list[dict[str, Any]], namespace: str) -> Restrictions | None:
    """The effective restrictions of the principal's grants on ``namespace``; None when it holds none there.

    GLOBAL-scoped grants do not participate: platform privileges flow through the global roles and the Cedar layer.
    """
    namespace_grants = [item for item in items if item.get("resourceId") == namespace]
    return restrictive_merge(namespace_grants) if namespace_grants else None


def restrictive_merge(grants: list[dict[str, Any]]) -> Restrictions:
    """Deny-wins merge: an unrestricted grant never erases another grant's restriction.

    Lists are unioned, not intersected: intersecting ``[a]`` with ``[b]`` would deny both, though each was granted.
    """
    denied: dict[str, set[str]] = {}
    for grant in grants:
        denylist = grant.get("columnDenylist")
        if not isinstance(denylist, dict):
            continue
        for table, cols in denylist.items():
            if isinstance(cols, list):
                denied.setdefault(table, set()).update(cols)

    return Restrictions(
        table_allowlist=union_of_declared(grants, "tableAllowlist"),
        column_denylist={t: sorted(c) for t, c in sorted(denied.items()) if c} or None,
        allowed_metrics=union_of_declared(grants, "allowedMetrics"),
    )


def union_of_declared(grants: list[dict[str, Any]], field_name: str) -> list[str] | None:
    """Union of ``field_name`` across the grants declaring it; None if none declare it, and [] permits nothing."""
    declared = False
    merged: set[str] = set()
    for grant in grants:
        value = grant.get(field_name)
        if isinstance(value, list):
            declared = True
            merged.update(value)
    return sorted(merged) if declared else None
