# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve principal identity, roles, and data-access restrictions from DynamoDB.

Mirrors the control-plane authorizer's role resolution logic: queries the
ResourceRoleMappings PrincipalIndex GSI for User:: and Group:: keys,
returning globalRoles, resourceRoles, and the merged table/column restrictions
for a specific namespace.

Used by the invoke() entrypoint to populate the profile before orchestration.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import structlog
from coa_common import build_principal_keys, resolve_region, sync_boto_config
from coa_common.dao import DynamoDBDAO
from coa_common.data_restrictions import (
    UnreadableGrantError,
    namespace_restrictions,
    read_principal_grants,
    require_readable,
)
from coa_common.metric_grant_read import grant_table

from .exceptions import GrantUnreadableError

# Re-export for callers that historically imported this from coa_serve. The
# canonical location is ``coa_common.principal_keys``; keeping the alias here
# avoids churn in packages that already ``from coa_serve.role_resolver import
# build_principal_keys``.
__all__ = ["ResolvedProfile", "build_principal_keys", "metric_allowed", "resolve_profile"]

logger = structlog.get_logger(__name__)

_AWS_REGION = resolve_region()


def metric_allowed(profile: dict, metric_id: str, metric_name: str) -> bool:
    """Apply the resolved caller's metric grant to execution and prompt context.

    An absent constraint is unrestricted. An empty or unreadable declared list
    permits nothing; a readable list permits an exact metric id or name.
    """
    allowed = profile.get("allowedMetrics")
    if allowed is None:
        return True
    if not isinstance(allowed, list) or not all(isinstance(name, str) for name in allowed):
        return False
    if not allowed:
        return False
    aliases = profile.get("_coa_metric_names")
    return (
        any(isinstance(value, str) and bool(value) and value in allowed for value in (metric_id, metric_name))
        or isinstance(aliases, list)
        and all(isinstance(name, str) for name in aliases)
        and metric_name in aliases
    )


@dataclass
class ResolvedProfile:
    """Resolved identity, roles, and data-access restrictions for a principal."""

    user_id: str
    groups: list[str] = field(default_factory=list)
    global_roles: list[str] = field(default_factory=list)
    resource_roles: list[dict[str, str]] = field(default_factory=list)
    table_allowlist: list[str] | None = None
    column_denylist: dict[str, list[str]] | None = None
    allowed_metrics: list[str] | None = None
    metric_name_aliases: list[str] | None = None
    # JWT ``email`` claim, empty when the token has none. Carried for DISPLAY
    # only (the rationale panel's Principal row) — ``user_id`` stays the key for
    # grant lookup, Cedar, and session tracking, since it is the one claim every
    # IdP guarantees. Injected from the validated token, which also overwrites
    # any client-supplied ``profile["email"]``.
    email: str = ""

    def inject_into(self, profile: dict[str, Any]) -> None:
        """Inject resolved fields into a mutable profile dict."""
        profile.pop("_coa_metric_names", None)
        if self.metric_name_aliases:
            profile["_coa_metric_names"] = self.metric_name_aliases
        profile["userId"] = self.user_id
        if self.email:
            profile["email"] = self.email
        if self.groups:
            profile["groups"] = self.groups
        if self.global_roles:
            profile["globalRoles"] = self.global_roles
        if self.resource_roles:
            profile["resourceRoles"] = self.resource_roles
        if self.table_allowlist is not None:
            profile["tableAllowlist"] = self.table_allowlist
        if self.column_denylist:
            profile["columnDenylist"] = self.column_denylist
        if self.allowed_metrics is not None:
            profile["allowedMetrics"] = self.allowed_metrics


def resolve_profile(
    user_id: str,
    groups: list[str],
    namespace: str = "",
    email: str = "",
) -> ResolvedProfile:
    """Resolve roles and data-access restrictions for a principal.

    Queries the PrincipalIndex GSI for User::<sub>, User::<email>, and
    Group::<group> keys. Querying both sub and email handles the case where
    grants were written against the user's email address (e.g. by namespace
    creation or manual bootstrap) while the JWT sub is a Cognito UUID.

    For the target namespace, merges tableAllowlist and columnDenylist deny-wins
    (see :func:`_restrictive_merge`).

    If no namespace is provided, only roles are resolved (no table/column merge).
    If RRM_TABLE_NAME is not configured, fails closed: no table cannot establish an unrestricted metric grant.

    Raises:
        Exception: Propagates a grant-lookup failure. Resolution must not fall
            back to a partial read — restrictions derived from a subset of the
            grants are more permissive than the truth, so a transient DynamoDB
            error would widen data access.
    """
    result = ResolvedProfile(user_id=user_id, groups=groups, email=email)

    table = grant_table()
    if not table:
        raise GrantUnreadableError("Unable to read the caller's grant on this namespace")

    # Authorization is on the synchronous serve invoke() request path. Opt into
    # the fail-fast profile instead of inheriting the DAO's background
    # 30-second/three-attempt default (matches the Cedar policy loader's #1092 fix).
    dao = DynamoDBDAO(table, region=_AWS_REGION, config=sync_boto_config())

    principal_keys = build_principal_keys(user_id=user_id, email=email, groups=groups)

    # Collect all grant items for this principal: every page, and a failure fails the resolution rather than
    # degrading to a partial read (coa_common.data_restrictions.read_principal_grants), matching the control-plane
    # authorizer's fail-closed posture.
    all_items = read_principal_grants(dao, principal_keys)

    # Resolve roles from all items
    for item in all_items:
        role = item.get("role", "")
        resource_id = item.get("resourceId", "")
        if resource_id == "GLOBAL" and role:
            result.global_roles.append(role)
        elif resource_id and role:
            result.resource_roles.append({"role": role, "resourceUID": resource_id})

    # Resolve table/column restrictions for the target namespace
    if namespace:
        _merge_data_restrictions(result, all_items, namespace)

    return result


def _merge_data_restrictions(
    result: ResolvedProfile,
    items: list[dict[str, Any]],
    namespace: str,
) -> None:
    """Compute the effective data restrictions for ``namespace`` onto ``result`` (coa_common.data_restrictions).

    Scoped to grants on THIS namespace; GLOBAL-scoped grants do not participate, and restrictions accumulate across
    grants (deny wins). metric-service reads ``allowedMetrics`` with the same functions.
    """
    try:
        require_readable(items, namespace)
    except UnreadableGrantError as exc:
        raise GrantUnreadableError("Unable to read the caller's grant on this namespace") from exc
    effective = namespace_restrictions(items, namespace)
    if effective is None:
        return
    result.table_allowlist = effective.table_allowlist
    result.column_denylist = effective.column_denylist
    result.allowed_metrics = effective.allowed_metrics
