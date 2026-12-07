# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Strands tools for namespace and platform grants (``grant.smithy``), on the AdminAgent.

A grant gives a principal (a user or a group) one COA role in this run's
namespace, optionally narrowed by data restrictions; a platform grant gives
one platform role (``platform-admin``, ``platform-viewer``) everywhere. COA
checks only that the role exists; it has no ceiling (a maintainer can mint
owners) and no last-owner or last-admin protection. These tools add the
safeguards COA lacks:

- The grant and revoke tools are dry runs first and need the preview's
  confirmation code.
- ``Agent`` principals are refused: COA stores them, but its authorizer
  resolves a caller's roles from ``User::`` and ``Group::`` principal keys
  only, so an Agent grant gives nothing.
- Restrictions are sent camelCase only. COA silently ignores snake_case
  ``table_allowlist``/``column_denylist``/``allowed_metrics`` and stores the
  grant UNRESTRICTED.
- Revoking the namespace's last ``namespace-owner``/``namespace-maintainer``
  grant to a user or group is refused: only a platform-admin could recover
  the namespace. COA has no conditional delete, so one process-wide lock
  covers every applied revoke and change (see ``_serialized``); two server
  processes revoking at the same moment can still both pass the check.
- COA has no UpdateGrant, and a principal holds each role at most once (the
  grant's key is principal + role), so ``change_grant`` revokes and
  re-creates the grant in one confirmed step, and restores the original if
  the re-create fails. It refuses a caller who cannot see the grant's table
  and column restrictions (COA hides them without ``viewSource``), and the
  only owner/maintainer grant the caller holds unless they are a
  platform-admin (the re-create could be refused).
- A principal's grants merge (``coa_common.data_restrictions``); the previews
  report ``widensAccess`` from that merge (see ``_MERGE_NOTE``).
- ``revoke_grant`` acts only on a grant listed in this namespace (COA answers
  200 for any id, existing or not); ``revoke_platform_grant`` only on a
  listed platform grant.
- Revoking the last ``platform-admin`` grant to a user or group is refused,
  and the preview warns when a platform grant is one of COA's deploy-seeded
  IdP group mappings (``grantedBy: "system"``), which the next COA deploy
  re-creates.
"""

from __future__ import annotations

import functools
import inspect
import json
import re
import threading
import time
import uuid
from typing import Any, Literal

import structlog
from coa_common.data_restrictions import restrictive_merge
from coa_common.principal_keys import sanitize_principal_key
from coa_control_plane_server.models.create_grant_request import CreateGrantRequest
from coa_control_plane_server.models.create_platform_grant_request import CreatePlatformGrantRequest
from coa_control_plane_server.models.principal_type import PrincipalType as CoaPrincipalType
from strands import tool
from strands.types.tools import AgentTool

from coa_workflow_agents.clients.coa_api_client import (
    LIST_GRANTS_MAX_RESULTS,
    LIST_PRINCIPAL_GRANTS_MAX_RESULTS,
    CoaApiClient,
    CoaApiError,
    is_client_token_conflict,
)
from coa_workflow_agents.tools._shared import ROLE_ID, as_list, build_model, collect_pages, confirmation_code

logger = structlog.get_logger(__name__)

# The principal types a grant tool accepts: COA's PrincipalType minus Agent
# (see the module docstring). The tool schema needs a Literal; a test pins it
# to the generated enum.
PrincipalType = Literal["User", "Group"]
_GRANTABLE_TYPES = frozenset({CoaPrincipalType.USER.value, CoaPrincipalType.GROUP.value})
_RESTRICTIONS = {
    "table_allowlist": "tableAllowlist",
    "column_denylist": "columnDenylist",
    "allowed_metrics": "allowedMetrics",
}

# change_grant's failure re-read: the principal listing is eventually consistent,
# so wait about 2 s in total for a just-written grant to show.
_REREAD_ATTEMPTS = 3
_REREAD_DELAY_S = 1.0
# The two roles with full control of a namespace (seed policies).
_CONTROL_ROLES = frozenset({"namespace-owner", "namespace-maintainer"})
_PLATFORM_ADMIN = "platform-admin"
# The namespaceId COA gives a platform grant in a principal's own listing.
_GLOBAL = "GLOBAL"
# COA's principal id rule (coa_common.constants.validate_principal_id).
_PRINCIPAL_ID = re.compile(r'[^<>"`\\#|\x00-\x1f\x7f]{1,256}')
_GRANT_ID = re.compile(r"[A-Za-z0-9_-]{1,1024}")
# grant.smithy restriction bounds (coa_control_plane.grants.contract).
_MAX_ITEMS = 1000
_TABLE_MAX = 1024
_COLUMN_MAX = 1024
_METRIC_MAX = 256


def _grant_request(body: dict[str, Any]) -> CreateGrantRequest:
    """The generated request for a grant body (camelCase keys); a misspelled restriction key raises."""
    return build_model(CreateGrantRequest, "grant_role", **body)


def _code(*parts: Any) -> str:
    return confirmation_code(json.dumps(parts, sort_keys=True))


def _may_have_committed(exc: Exception) -> bool:
    """False only for a 4xx other than 409, the one answer that proves COA refused a create."""
    return not (isinstance(exc, CoaApiError) and 400 <= exc.status_code < 500 and exc.status_code != 409)


def _check_principal(principal_type: str, principal_id: str) -> None:
    if principal_type == CoaPrincipalType.AGENT.value:
        raise ValueError(
            "Agent principals are refused: COA stores them but its authorizer reads only User and Group grants, "
            "so they grant nothing"
        )
    if principal_type not in _GRANTABLE_TYPES:
        raise ValueError("principal_type must be 'User' or 'Group'")
    if not isinstance(principal_id, str) or not _PRINCIPAL_ID.fullmatch(principal_id) or "::" in principal_id:
        raise ValueError("principal_id must be 1-256 characters without < > \" ` \\ # |, '::' or control characters")


def _check_strings(label: str, values: Any, limit: int) -> list[str]:
    if not isinstance(values, list) or len(values) > _MAX_ITEMS:
        raise ValueError(f"{label} must be a list of at most {_MAX_ITEMS} names")
    if any(not isinstance(v, str) or not v or len(v) > limit for v in values):
        raise ValueError(f"{label} entries must be non-empty strings of at most {limit} characters")
    return list(values)


def _restrictions(
    table_allowlist: list[str] | None,
    column_denylist: dict[str, list[str]] | None,
    allowed_metrics: list[str] | None,
) -> dict[str, Any]:
    """COA's camelCase restriction fields that were given (``[]`` is kept: it means deny all)."""
    out: dict[str, Any] = {}
    if table_allowlist is not None:
        out["tableAllowlist"] = _check_strings("table_allowlist", table_allowlist, _TABLE_MAX)
    if allowed_metrics is not None:
        out["allowedMetrics"] = _check_strings("allowed_metrics", allowed_metrics, _METRIC_MAX)
    if column_denylist is not None:
        if not isinstance(column_denylist, dict) or len(column_denylist) > _MAX_ITEMS:
            raise ValueError(f"column_denylist must map at most {_MAX_ITEMS} table names to column lists")
        checked: dict[str, list[str]] = {}
        for table, columns in column_denylist.items():
            if not isinstance(table, str) or not table or len(table) > _TABLE_MAX:
                raise ValueError(f"column_denylist table names must be 1-{_TABLE_MAX} characters")
            checked[table] = _check_strings(f"column_denylist[{table!r}]", columns, _COLUMN_MAX)
        out["columnDenylist"] = checked
    return out


def principal_key(principal_type: str, principal_id: str) -> str:
    """COA's principal key, the form its grant filters take (``User::alice%2B1@example.com``)."""
    return f"{principal_type}::{sanitize_principal_key(principal_id)}"


def _principal_filter(principal_type: str | None, principal_id: str | None) -> str | None:
    """The list tools' optional filter: both arguments or neither, checked, as COA's principal key."""
    if (principal_type is None) != (principal_id is None):
        raise ValueError("pass both principal_type and principal_id, or neither")
    if principal_type is None or principal_id is None:
        return None
    _check_principal(principal_type, principal_id)
    return principal_key(principal_type, principal_id)


def _grant_view(grant: dict[str, Any]) -> dict[str, Any]:
    keep = ("grantId", "principalType", "principalId", "role", "grantedBy", "grantedAt")
    view = {k: grant.get(k) for k in keep}
    for k in _RESTRICTIONS.values():
        if grant.get(k) is not None:
            view[k] = grant[k]
    return view


def _is_last_control_grant(grants: list[dict[str, Any]], grant: dict[str, Any]) -> bool:
    """True when ``grant`` is the namespace's only owner/maintainer grant (Agent grants authorize nothing)."""
    if grant.get("role") not in _CONTROL_ROLES:
        return False
    return not any(
        g.get("role") in _CONTROL_ROLES
        and g.get("principalType") in _GRANTABLE_TYPES
        and g.get("grantId") != grant.get("grantId")
        for g in grants
    )


def _widens(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """True when ``new`` restrictions let a principal read more than ``old`` (a missing key is unrestricted)."""
    for key, was in old.items():
        now = new.get(key)
        if now is None:
            return True
        if key == "columnDenylist":
            if any(set(cols) - set(now.get(table, ())) for table, cols in was.items()):
                return True
        elif set(now) - set(was):
            return True
    return False


def _effective(grants: list[dict[str, Any]]) -> dict[str, Any]:
    """What a principal's grants add up to, by COA's own merge.

    Allowed tables and metrics are unioned across the grants that name them, denied columns accumulate, and a
    grant with no restriction erases none. Only the restricted fields are present, so a missing key means
    unrestricted. This sees only what the listing shows: a caller who cannot view the source gets no table or
    column restrictions in it.
    """
    merged = restrictive_merge(grants)
    found = {
        "tableAllowlist": merged.table_allowlist,
        "columnDenylist": merged.column_denylist,
        "allowedMetrics": merged.allowed_metrics,
    }
    return {k: v for k, v in found.items() if v is not None}


def _same_principal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Same COA principal key, so ``Alice@X.com`` and ``alice@x.com`` are one user."""
    return principal_key(str(a.get("principalType")), str(a.get("principalId"))) == principal_key(
        str(b.get("principalType")), str(b.get("principalId"))
    )


# Module-wide on purpose: the runs of one server process share it, and each run builds its own tools.
_WRITE_LOCK = threading.Lock()
_LOCK_WAIT_S = 60.0


def _serialized(fn: Any) -> Any:
    """Run an ``apply=True`` call under the one process-wide write lock: its list, check and write must not interleave.

    A preview writes nothing, so it takes no lock. A call that cannot get the lock within ``_LOCK_WAIT_S`` is
    refused as ``busy`` rather than waiting indefinitely behind a stuck one.
    """
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not signature.bind(*args, **kwargs).arguments.get("apply"):
            return fn(*args, **kwargs)
        if not _WRITE_LOCK.acquire(timeout=_LOCK_WAIT_S):
            logger.warning("grant_write_busy", tool_name=fn.__name__)
            return {
                "error": "busy",
                "errors": ["another grant change is running in this server; try again in a moment"],
            }
        try:
            return fn(*args, **kwargs)
        finally:
            _WRITE_LOCK.release()

    return wrapper


_MERGE_NOTE = (
    "A principal's grants merge: allowed tables and metrics add up across the grants that name them, and denied "
    "columns add up too, so a grant that adds an allowlist widens what the principal reads, and revoking the only "
    "grant that names a restriction unrestricts the rest. A Group grant applies to every member. widensAccess "
    "compares this principal's own grants only: the grants of a user's groups are not visible here, so false is "
    "not a guarantee."
)
_BLIND_NOTE = "COA hides table and column restrictions from you, so widensAccess may understate what changes."


def _last_owner() -> dict[str, Any]:
    return {
        "error": "last_owner",
        "errors": [
            "this is the namespace's last namespace-owner/namespace-maintainer grant; grant the role to someone else "
            "first"
        ],
    }


def build_grant_tools(client: CoaApiClient, namespace_id: str) -> list[AgentTool]:
    """Build the namespace and platform grant tools, bound to one namespace (for the namespace tools) + API client."""

    def all_grants(principal: str | None = None) -> list[dict[str, Any]]:
        return collect_pages(
            lambda tok: client.list_namespace_grants(
                namespace_id, principal=principal, next_token=tok, max_results=LIST_GRANTS_MAX_RESULTS
            ),
            "grants",
        )

    def all_my_grants() -> list[dict[str, Any]]:
        return collect_pages(
            lambda tok: client.list_my_grants(next_token=tok, max_results=LIST_PRINCIPAL_GRANTS_MAX_RESULTS), "grants"
        )

    viewable: list[bool] = []

    def can_view_source() -> bool:
        """Whether COA shows this caller table and column restrictions (it hides them without ``viewSource``).

        Only a clear answer is kept for the run: success, or a 403. Any other failure counts as no for this call
        and is probed again next time.
        """
        if viewable:
            return viewable[0]
        try:
            client.list_sources(namespace_id, max_results=1)
        except CoaApiError as exc:
            if exc.status_code == 403:
                viewable.append(False)
            return False
        except OSError:
            return False
        viewable.append(True)
        return True

    def would_lock_caller_out(grant: dict[str, Any]) -> bool:
        """True when ``grant`` is the only owner/maintainer grant the caller holds here and they are no admin.

        After the revoke the caller may not be allowed to re-create it.
        """
        mine = all_my_grants()
        if any(g.get("namespaceId") == _GLOBAL and g.get("role") == _PLATFORM_ADMIN for g in mine):
            return False
        control = {
            g.get("grantId") for g in mine if g.get("namespaceId") == namespace_id and g.get("role") in _CONTROL_ROLES
        }
        return control == {grant.get("grantId")}

    @tool
    def list_grants(principal_type: PrincipalType | None = None, principal_id: str | None = None) -> dict[str, Any]:
        """List the grants in this run's namespace (``ListNamespaceGrants``, read-only; every page).

        Pass both ``principal_type`` and ``principal_id`` to see one
        principal's grants only.

        Args:
            principal_type: ``User`` or ``Group`` (with ``principal_id``).
            principal_id: The user's email or the group name.

        Returns:
            ``{grants: [{grantId, principalType, principalId, role, grantedBy,
            grantedAt, tableAllowlist?, columnDenylist?, allowedMetrics?}], count}``.
        """
        grants = [_grant_view(g) for g in all_grants(_principal_filter(principal_type, principal_id))]
        return {"grants": grants, "count": len(grants)}

    @tool
    def list_my_grants() -> dict[str, Any]:
        """List the caller's own grants in every namespace (``ListPrincipalGrants``, read-only).

        Platform grants appear with ``namespaceId: "GLOBAL"``.

        Returns:
            ``{grants: [...], count}``.
        """
        grants = all_my_grants()
        return {"grants": grants, "count": len(grants)}

    @tool
    def grant_role(
        principal_type: PrincipalType,
        principal_id: str,
        role: str,
        table_allowlist: list[str] | None = None,
        column_denylist: dict[str, list[str]] | None = None,
        allowed_metrics: list[str] | None = None,
        apply: bool = False,
        confirmation_code: str | None = None,
    ) -> dict[str, Any]:
        """Grant a principal a role in this run's namespace (``CreateGrant``): DRY RUN unless ``apply=True``.

        The preview checks the role exists here, shows the principal's
        current grants, and returns a ``confirmationCode``; ``apply=True`` with
        that code creates the grant. ``namespace-owner`` and
        ``namespace-maintainer`` give full control of the namespace,
        including granting and deleting. A principal can hold each role once
        (COA 409 for a repeat). The restrictions apply to everything the
        principal reads here, and they merge across the principal's grants:
        allowed tables and metrics add up and denied columns add up, so a
        second grant with its own allowlist WIDENS what the principal can
        read. The preview's ``widensAccess`` says so. An empty list allows
        nothing. A Group grant applies to every member.

        Args:
            principal_type: ``User`` (an email) or ``Group`` (an IdP group name).
            principal_id: The user's email or the group name.
            role: A namespace role id (see ``list_roles``), e.g. ``data-analyst``.
            table_allowlist: Only these tables can be queried.
            column_denylist: ``{table: [columns]}`` that cannot be read.
            allowed_metrics: Only these metrics can be used.
            apply: ``False`` (default) = preview only; ``True`` = grant.
            confirmation_code: The ``confirmationCode`` from the preview.

        Returns:
            Preview: ``{dryRun: True, grant: {...}, fullControl, widensAccess,
            existingGrants, confirmationCode, note}``. Applied: ``{dryRun:
            False, grant: {grantId, ...}}``. Refused: ``{error: "refused" |
            "confirmation", errors}``.

        Raises:
            ValueError: an Agent principal, a malformed id or role, or bad
                restrictions, before any call to COA.
        """
        _check_principal(principal_type, principal_id)
        if not isinstance(role, str) or not ROLE_ID.fullmatch(role):
            raise ValueError("role must be a role id: 1-128 letters, digits, '_' or '-'")
        restrictions = _restrictions(table_allowlist, column_denylist, allowed_metrics)
        roles = {str(r.get("roleId")) for r in as_list(client.list_namespace_roles(namespace_id).get("roles"))}
        if role not in roles:
            return {
                "error": "refused",
                "errors": [f"role {role!r} is not a role of this namespace; use one of {sorted(roles)}"],
            }
        current = [_grant_view(g) for g in all_grants(principal_key(principal_type, principal_id))]
        if any(g.get("role") == role for g in current):
            return {"error": "refused", "errors": [f"{principal_type} {principal_id!r} already holds {role!r} here"]}
        body = {"principalType": principal_type, "principalId": principal_id, "role": role, **restrictions}
        code = _code("grant", namespace_id, body)
        if not apply:
            note = (
                "Nothing was changed. To grant it, call again with apply=True and this confirmationCode. " + _MERGE_NOTE
            )
            if not can_view_source():
                note += " " + _BLIND_NOTE
            return {
                "dryRun": True,
                "grant": body,
                "fullControl": role in _CONTROL_ROLES,
                # With no grants yet the empty merge has no keys, so a first grant widens nothing.
                "widensAccess": _widens(_effective(current), _effective([*current, body])),
                "existingGrants": current,
                "confirmationCode": code,
                "note": note,
            }
        if confirmation_code != code:
            return {
                "error": "confirmation",
                "errors": ["apply=True needs the confirmationCode from a preview of exactly this grant"],
            }
        # A fresh token per tool call: a retried request replays, not 409s.
        try:
            created = client.create_grant(namespace_id, _grant_request(body), client_token=str(uuid.uuid4()))
        except CoaApiError as exc:
            # A business-rule 409: the same grant was created after the preview.
            if exc.status_code == 409 and not is_client_token_conflict(exc):
                return {
                    "error": "refused",
                    "errors": [f"{principal_type} {principal_id!r} already holds {role!r} here (granted meanwhile)"],
                }
            raise
        return {"dryRun": False, **created}

    @tool
    @_serialized
    def revoke_grant(grant_id: str, apply: bool = False, confirmation_code: str | None = None) -> dict[str, Any]:
        """Revoke a grant in this run's namespace (``DeleteGrant``): DRY RUN unless ``apply=True``.

        The grant must be one ``list_grants`` returns here. Revoking the
        namespace's last ``namespace-owner``/``namespace-maintainer`` grant is
        refused, because only a platform-admin could then manage it. Access
        goes as soon as COA's role cache expires (up to a minute). A
        principal's grants merge, so revoking the only grant that names a
        restriction unrestricts the principal's other grants (for a Group
        grant, every member): the preview lists the principal's other grants
        and sets ``widensAccess``.

        Args:
            grant_id: The ``grantId`` from ``list_grants``.
            apply: ``False`` (default) = preview only; ``True`` = revoke.
            confirmation_code: The ``confirmationCode`` from the preview.

        Returns:
            Preview: ``{dryRun: True, grant: {...}, otherGrants,
            widensAccess, confirmationCode, note}``. Applied: ``{dryRun:
            False, revoked: True, grant: {...}}`` (keep it
            to re-create the grant). Refused: ``{error: "not_found" |
            "last_owner" | "confirmation" | "busy", errors}``.
        """
        if not isinstance(grant_id, str) or not _GRANT_ID.fullmatch(grant_id):
            raise ValueError("grant_id must be a grantId from list_grants")
        grants = all_grants()
        grant = next((g for g in grants if g.get("grantId") == grant_id), None)
        if grant is None:
            return {
                "error": "not_found",
                "errors": [f"no grant {grant_id!r} in this namespace; copy it from list_grants"],
            }
        if _is_last_control_grant(grants, grant):
            return _last_owner()
        view = _grant_view(grant)
        code = _code("revoke", namespace_id, view)
        if not apply:
            others = [_grant_view(g) for g in grants if g is not grant and _same_principal(g, grant)]
            note = (
                "Nothing was changed. To revoke it, call again with apply=True and this confirmationCode. "
                + _MERGE_NOTE
            )
            if not can_view_source():
                note += " " + _BLIND_NOTE
            return {
                "dryRun": True,
                "grant": view,
                "otherGrants": others,
                # With no grant left the principal has no access at all, which is not a wider one.
                "widensAccess": bool(others) and _widens(_effective([view, *others]), _effective(others)),
                "confirmationCode": code,
                "note": note,
            }
        if confirmation_code != code:
            return {"error": "confirmation", "errors": ["apply=True needs the confirmationCode from a preview of it"]}
        client.delete_grant(namespace_id, grant_id)
        return {"dryRun": False, "revoked": True, "grant": view}

    @tool
    @_serialized
    def change_grant(
        grant_id: str,
        table_allowlist: list[str] | None = None,
        column_denylist: dict[str, list[str]] | None = None,
        allowed_metrics: list[str] | None = None,
        clear_restrictions: list[str] | None = None,
        apply: bool = False,
        confirmation_code: str | None = None,
    ) -> dict[str, Any]:
        """Change a grant's data restrictions (``DeleteGrant`` + ``CreateGrant``): DRY RUN unless ``apply=True``.

        COA cannot edit a grant, and a principal holds each role once, so
        this REVOKES the grant and re-creates it with the same principal and
        role and the new restrictions. WARNING: between the two calls the
        principal briefly has no grant of this role (COA's role cache, up to
        a minute, usually hides it, but a request in that moment can be
        refused). For that moment this grant's restrictions also stop limiting
        the principal's other roles, because COA applies a grant's
        restrictions to all of a principal's roles; if the re-create fails,
        the original grant is re-created.
        A restriction you leave out keeps its current value; name it in
        ``clear_restrictions`` to remove it (which WIDENS access: no
        restriction means unrestricted). An empty list allows nothing. The
        preview's ``widensAccess`` is true when the change would let the
        principal read more once all of the principal's grants are merged (a
        restriction cleared, an allowlist naming a table or metric the old
        one did not, or a denylist naming fewer columns). COA hides a grant's
        table and column restrictions from a caller who cannot view the
        namespace's sources, so for such a caller the change is refused:
        re-creating the grant from what that caller sees could drop them. So
        is changing the only owner/maintainer grant the caller holds, unless
        the caller is a platform-admin, because the caller may not be allowed
        to re-create it after the revoke. The preview shows the grant before
        and after and returns a ``confirmationCode``; ``apply=True`` with that
        code makes the change.
        The namespace's last ``namespace-owner``/``namespace-maintainer``
        grant is refused, as for ``revoke_grant``.

        Args:
            grant_id: The ``grantId`` from ``list_grants``.
            table_allowlist: New list of the only tables that can be queried.
            column_denylist: New ``{table: [columns]}`` that cannot be read.
            allowed_metrics: New list of the only metrics that can be used.
            clear_restrictions: Restrictions to remove: any of
                ``table_allowlist``, ``column_denylist``, ``allowed_metrics``.
            apply: ``False`` (default) = preview only; ``True`` = change it.
            confirmation_code: The ``confirmationCode`` from the preview.

        Returns:
            Preview: ``{dryRun: True, previous: {...}, grant: {...},
            widensAccess, confirmationCode, note}``. Applied: ``{dryRun:
            False, changed: True, grant: {grantId, ...}, previous}``. Refused
            (nothing changed): ``{error: "not_found" | "last_owner" |
            "refused" | "confirmation" | "busy", errors}``. Revoke outcome unknown (a
            timeout or 5xx on the revoke): ``{error: "partial", errors,
            restored: None, current: None, previous, note}``; nothing was
            re-created. Re-create failed after the revoke:
            ``{error: "partial", errors, restored, current,
            previous, note}``, where ``current`` is the principal's grant of
            this role as re-read after the failure. ``current: None`` with
            ``restored: False``: COA refused every create outright, so it has
            none now: re-create ``previous`` with ``grant_role``. ``current``
            set with ``restored: False``: the role was granted again meanwhile
            with other restrictions; compare ``current`` with ``previous``.
            With ``restored: None``: the re-read failed, still showed the revoked
            grant, showed none after a create that may have committed, or the
            revoke's own outcome is unknown, so check ``list_grants`` first. A
            failed call whose change COA had committed anyway reports
            ``changed: True``.

        Raises:
            ValueError: a malformed id, bad restrictions, an unknown or
                clashing ``clear_restrictions`` entry, nothing to change, or
                a stored restriction the request model refuses, before any
                change in COA.
        """
        if not isinstance(grant_id, str) or not _GRANT_ID.fullmatch(grant_id):
            raise ValueError("grant_id must be a grantId from list_grants")
        to_clear = list(clear_restrictions or [])
        unknown = sorted(set(to_clear) - set(_RESTRICTIONS))
        if unknown:
            raise ValueError(f"clear_restrictions can only name {sorted(_RESTRICTIONS)}; got {unknown}")
        changes = _restrictions(table_allowlist, column_denylist, allowed_metrics)
        clashing = sorted(f for f in to_clear if _RESTRICTIONS[f] in changes)
        if clashing:
            raise ValueError(f"{clashing} are both set and cleared")
        if not changes and not to_clear:
            raise ValueError("nothing to change: pass a new restriction or clear_restrictions")

        grants = all_grants()
        grant = next((g for g in grants if g.get("grantId") == grant_id), None)
        if grant is None:
            return {
                "error": "not_found",
                "errors": [f"no grant {grant_id!r} in this namespace; copy it from list_grants"],
            }
        if grant.get("principalType") not in _GRANTABLE_TYPES:
            return {"error": "refused", "errors": ["only User and Group grants can be changed"]}
        if _is_last_control_grant(grants, grant):
            return _last_owner()
        if not can_view_source():
            return {
                "error": "refused",
                "errors": [
                    "COA hides a grant's table and column restrictions from a caller who cannot view the "
                    "namespace's sources, so re-creating this grant from here could drop them; change it from a "
                    "session that can view them"
                ],
            }
        if would_lock_caller_out(grant):
            return {
                "error": "refused",
                "errors": [
                    "this is the only owner/maintainer grant you hold here, and you are no platform-admin: after "
                    "the revoke, COA may refuse you the re-create; change it from another owner's session"
                ],
            }
        previous = _grant_view(grant)
        old_restrictions = {k: previous[k] for k in _RESTRICTIONS.values() if k in previous}
        new_restrictions = {**old_restrictions, **changes}
        for field in to_clear:
            new_restrictions.pop(_RESTRICTIONS[field], None)
        if new_restrictions == old_restrictions:
            return {"error": "refused", "errors": ["the grant already has exactly these restrictions"]}
        identity = {k: previous[k] for k in ("principalType", "principalId", "role")}
        body = {**identity, **new_restrictions}
        # Both requests are built before the revoke: a value the model refuses must fail while nothing has changed.
        create_request = _grant_request(body)
        restore_request = _grant_request({**identity, **old_restrictions})
        code = _code("change", namespace_id, previous, body)
        if not apply:
            note = (
                "Nothing was changed. Applying revokes this grant and re-creates it with the new "
                "restrictions; the principal has no grant of this role for a moment in between. COA applies a "
                "grant's restrictions to all of the principal's roles, so for that moment this grant's "
                "restrictions also stop limiting their other roles. To change it, call again with apply=True "
                "and this confirmationCode. " + _MERGE_NOTE
            )
            others = [_grant_view(g) for g in grants if g is not grant and _same_principal(g, grant)]
            return {
                "dryRun": True,
                "previous": previous,
                "grant": body,
                "widensAccess": _widens(_effective([previous, *others]), _effective([body, *others])),
                "confirmationCode": code,
                "note": note,
            }
        if confirmation_code != code:
            return {
                "error": "confirmation",
                "errors": [
                    "apply=True needs the confirmationCode from a fresh preview of exactly this change "
                    "(the code changes when the grant changes)"
                ],
            }
        try:
            client.delete_grant(namespace_id, grant_id)
        except (CoaApiError, OSError) as exc:
            if not _may_have_committed(exc):
                raise
            # A timeout or 5xx: COA may have revoked the grant. Nothing was re-created.
            return {
                "error": "partial",
                "errors": [f"{type(exc).__name__}: {str(exc)[:300]}"],
                "restored": None,
                "current": None,
                "previous": previous,
                "note": "Unknown whether the revoke happened: check list_grants before re-creating.",
            }
        try:
            created = client.create_grant(namespace_id, create_request, client_token=str(uuid.uuid4()))
        except (CoaApiError, OSError) as exc:
            errors = [f"{type(exc).__name__}: {str(exc)[:300]}"]
            # Whether some create may have left a grant: everything but a 4xx
            # other than 409 (a timeout, a 5xx, a 409 for an existing grant or
            # a still-running request) can mean COA holds one.
            landed = _may_have_committed(exc)
            # A business 409 means the role was granted again meanwhile, so a
            # restore would 409 too. Otherwise restore the original.
            if not (isinstance(exc, CoaApiError) and exc.status_code == 409 and not is_client_token_conflict(exc)):
                try:
                    client.create_grant(namespace_id, restore_request, client_token=str(uuid.uuid4()))
                    landed = True
                except (CoaApiError, OSError) as restore_exc:
                    errors.append(f"restore failed: {type(restore_exc).__name__}: {str(restore_exc)[:300]}")
                    landed = landed or _may_have_committed(restore_exc)
            # A create that timed out or answered 5xx may still have committed, so
            # which call raised says nothing reliable: report from a fresh read. The
            # principal listing is eventually consistent, and a re-created grant has
            # the original's key, so the listing goes original → nothing → new: a held
            # grant with the revoked original's grantedAt is the original not yet gone
            # (a re-created grant gets a new one), and an empty listing after a create
            # that may have landed is the new grant not yet listed. Re-read a few times.
            unread: str | None = None
            held: list[dict[str, Any]] = []
            stale = False
            for attempt in range(_REREAD_ATTEMPTS):
                if attempt:
                    time.sleep(_REREAD_DELAY_S)
                try:
                    held = [
                        g
                        for g in all_grants(principal_key(identity["principalType"], identity["principalId"]))
                        if g.get("role") == identity["role"]
                    ]
                except (CoaApiError, OSError) as read_exc:
                    unread = f"re-read failed: {type(read_exc).__name__}: {str(read_exc)[:300]}"
                    break
                original_at = previous.get("grantedAt")
                stale = original_at is not None and any(g.get("grantedAt") == original_at for g in held)
                if not stale and (held or not landed):
                    break
            else:
                unread = (
                    "the re-read still lists the revoked original grant"
                    if stale
                    else "the re-read lists no grant of this role yet, but a create may have committed"
                )
            if unread is not None:
                return {
                    "error": "partial",
                    "errors": [*errors, unread],
                    "restored": None,
                    "current": None,
                    "previous": previous,
                    "note": (
                        "Unknown whether the principal holds this role now: check list_grants before re-creating."
                    ),
                }
            current = _grant_view(held[0]) if held else None
            restrictions = {k: current[k] for k in _RESTRICTIONS.values() if k in current} if current else None
            if restrictions == new_restrictions:
                return {
                    "dryRun": False,
                    "changed": True,
                    "grant": current,
                    "previous": previous,
                    "note": "A call failed, but COA had applied the change: the grant has the new restrictions.",
                }
            if restrictions == old_restrictions:
                note = "The change failed and the original grant was re-created; nothing changed overall."
            elif current is None:
                note = (
                    "The principal has NO grant of this role now, so any other grant they hold applies without "
                    "the revoked grant's restrictions: re-create previous with grant_role."
                )
            else:
                note = "The role was granted again meanwhile with other restrictions: see current."
            return {
                "error": "partial",
                "errors": errors,
                "restored": restrictions == old_restrictions,
                "current": current,
                "previous": previous,
                "note": note,
            }
        return {"dryRun": False, "changed": True, **created, "previous": previous}

    def all_platform_grants(principal: str | None = None) -> list[dict[str, Any]]:
        return collect_pages(
            lambda tok: client.list_platform_grants(
                principal=principal, next_token=tok, max_results=LIST_GRANTS_MAX_RESULTS
            ),
            "grants",
        )

    @tool
    def list_platform_grants(
        principal_type: PrincipalType | None = None, principal_id: str | None = None
    ) -> dict[str, Any]:
        """List the platform-wide grants (``ListPlatformGrants``, read-only; every page).

        Needs a platform role. Grants with ``grantedBy: "system"`` are the IdP
        group mappings COA's deploy creates. Pass both arguments to see one
        principal's platform grants only.

        Args:
            principal_type: ``User`` or ``Group`` (with ``principal_id``).
            principal_id: The user's email or the group name.

        Returns:
            ``{grants: [{grantId, principalType, principalId, role, grantedBy, grantedAt}], count}``.
        """
        grants = [_grant_view(g) for g in all_platform_grants(_principal_filter(principal_type, principal_id))]
        return {"grants": grants, "count": len(grants)}

    @tool
    def grant_platform_role(
        principal_type: PrincipalType,
        principal_id: str,
        role: str,
        apply: bool = False,
        confirmation_code: str | None = None,
    ) -> dict[str, Any]:
        """Grant a principal a PLATFORM role (``CreatePlatformGrant``): DRY RUN unless ``apply=True``.

        A platform role applies to every namespace. ``platform-admin`` gives
        full control of all of COA, including deleting any namespace and
        granting more admins; ``platform-viewer`` reads everything. The
        preview checks the role is a platform role, shows the principal's
        current platform grants, and returns a ``confirmationCode``;
        ``apply=True`` with that code creates the grant. Needs platform-admin.

        Args:
            principal_type: ``User`` (an email) or ``Group`` (an IdP group name).
            principal_id: The user's email or the group name.
            role: A platform role id (see ``list_roles``), e.g. ``platform-viewer``.
            apply: ``False`` (default) = preview only; ``True`` = grant.
            confirmation_code: The ``confirmationCode`` from the preview.

        Returns:
            Preview: ``{dryRun: True, grant: {...}, fullControl, existingGrants,
            confirmationCode, note}``. Applied: ``{dryRun: False, grant: {grantId, ...}}``.
            Refused: ``{error: "refused" | "confirmation", errors}``.

        Raises:
            ValueError: an Agent principal or a malformed id or role, before any call to COA.
        """
        _check_principal(principal_type, principal_id)
        if not isinstance(role, str) or not ROLE_ID.fullmatch(role):
            raise ValueError("role must be a role id: 1-128 letters, digits, '_' or '-'")
        roles = {str(r.get("roleId")) for r in as_list(client.list_platform_roles().get("roles"))}
        if role not in roles:
            return {
                "error": "refused",
                "errors": [f"role {role!r} is not a platform role; use one of {sorted(roles)}"],
            }
        current = [_grant_view(g) for g in all_platform_grants(principal_key(principal_type, principal_id))]
        if any(g.get("role") == role for g in current):
            return {
                "error": "refused",
                "errors": [f"{principal_type} {principal_id!r} already holds platform role {role!r}"],
            }
        body = {"principalType": principal_type, "principalId": principal_id, "role": role}
        code = _code("grant-platform", body)
        if not apply:
            return {
                "dryRun": True,
                "grant": body,
                "fullControl": role == _PLATFORM_ADMIN,
                "existingGrants": current,
                "confirmationCode": code,
                "note": "Nothing was changed. To grant it, call again with apply=True and this confirmationCode.",
            }
        if confirmation_code != code:
            return {
                "error": "confirmation",
                "errors": ["apply=True needs the confirmationCode from a preview of exactly this grant"],
            }
        try:
            created = client.create_platform_grant(
                build_model(CreatePlatformGrantRequest, "grant_platform_role", **body), client_token=str(uuid.uuid4())
            )
        except CoaApiError as exc:
            if exc.status_code == 409 and not is_client_token_conflict(exc):
                return {
                    "error": "refused",
                    "errors": [f"{principal_type} {principal_id!r} already holds {role!r} (granted meanwhile)"],
                }
            raise
        return {"dryRun": False, **created}

    @tool
    @_serialized
    def revoke_platform_grant(
        grant_id: str, apply: bool = False, confirmation_code: str | None = None
    ) -> dict[str, Any]:
        """Revoke a PLATFORM grant (``DeletePlatformGrant``): DRY RUN unless ``apply=True``.

        The grant must be one ``list_platform_grants`` returns. Revoking the
        last ``platform-admin`` grant to a user or group is refused: nobody
        could then create namespaces or grant platform roles. A grant with
        ``grantedBy: "system"`` is an IdP group mapping COA's deploy creates:
        the next COA deploy re-creates it. Needs platform-admin.

        Args:
            grant_id: The ``grantId`` from ``list_platform_grants``.
            apply: ``False`` (default) = preview only; ``True`` = revoke.
            confirmation_code: The ``confirmationCode`` from the preview.

        Returns:
            Preview: ``{dryRun: True, grant: {...}, confirmationCode, note}``.
            Applied: ``{dryRun: False, revoked: True, grant: {...}}``.
            Refused: ``{error: "not_found" | "last_admin" | "confirmation" | "busy", errors}``.
        """
        if not isinstance(grant_id, str) or not _GRANT_ID.fullmatch(grant_id):
            raise ValueError("grant_id must be a grantId from list_platform_grants")
        grants = all_platform_grants()
        grant = next((g for g in grants if g.get("grantId") == grant_id), None)
        if grant is None:
            return {
                "error": "not_found",
                "errors": [f"no platform grant {grant_id!r}; copy it from list_platform_grants"],
            }
        if grant.get("role") == _PLATFORM_ADMIN and not any(
            g.get("role") == _PLATFORM_ADMIN
            and g.get("principalType") in _GRANTABLE_TYPES
            and g.get("grantId") != grant_id
            for g in grants
        ):
            return {
                "error": "last_admin",
                "errors": ["this is the last platform-admin grant; grant platform-admin to someone else first"],
            }
        view = _grant_view(grant)
        code = _code("revoke-platform", view)
        if not apply:
            note = "Nothing was changed. To revoke it, call again with apply=True and this confirmationCode."
            # COA's deploy seeds only Group mappings, all with grantedBy "system".
            if grant.get("grantedBy") == "system" and grant.get("principalType") == CoaPrincipalType.GROUP.value:
                note += " This grant is an IdP group mapping from COA's deploy: the next COA deploy re-creates it."
            return {"dryRun": True, "grant": view, "confirmationCode": code, "note": note}
        if confirmation_code != code:
            return {"error": "confirmation", "errors": ["apply=True needs the confirmationCode from a preview of it"]}
        try:
            client.delete_platform_grant(grant_id)
        except CoaApiError as exc:
            # Unlike DeleteGrant, COA answers 404 when the grant went after the preview.
            if exc.status_code == 404:
                return {"error": "not_found", "errors": [f"platform grant {grant_id!r} was revoked meanwhile"]}
            raise
        return {"dryRun": False, "revoked": True, "grant": view}

    return [
        list_grants,
        list_my_grants,
        grant_role,
        revoke_grant,
        change_grant,
        list_platform_grants,
        grant_platform_role,
        revoke_platform_grant,
    ]


# grant_role, revoke_grant and change_grant are listed even though they default to a dry
# run: the gate authorizes the tool, and the confirmation code makes the
# change itself require a prior preview. The same holds for the platform pair.
MUTATING_TOOL_NAMES = frozenset(
    {
        "grant_role",
        "revoke_grant",
        "change_grant",
        "grant_platform_role",
        "revoke_platform_grant",
    }
)
