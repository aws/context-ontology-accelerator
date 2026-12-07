# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Strands tools for the AdminAgent: COA namespaces, health and roles.

Wraps ``namespace.smithy``, the health operations in ``control-plane.smithy``
and ``role.smithy``. Every namespace-scoped tool acts on the run's namespace
(``run_workflow``'s ``namespace_id``); none takes a namespace argument, so the
model cannot point one at another namespace. ``create_namespace`` returns the
new id, which the caller passes as ``namespace_id`` in a later call.

COA's own rules these tools follow:

- Status: only ACTIVE <-> ARCHIVED can be set. ARCHIVED freezes every change
  in the namespace, for every role, except reactivating and deleting it; reads
  and queries still work.
- Delete needs ARCHIVED (or DELETE_FAILED), is asynchronous and cannot be
  undone: sources, metrics, ontologies, grants, the DataZone project and the
  Athena workgroup all go, and the name becomes free again. It is done when
  GetNamespace answers 404 (or 403, once the delete removed the caller's own
  access: the end is then unconfirmed).
- ``delete_namespace`` is a dry run first, archives an ACTIVE namespace
  itself, and needs the dry run's confirmation code.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from coa_control_plane_server.models.create_namespace_request_content import CreateNamespaceRequestContent
from coa_control_plane_server.models.namespace_status import NamespaceStatus
from strands import tool
from strands.types.tools import AgentTool

from coa_workflow_agents.clients.coa_api_client import (
    LIST_METRICS_MAX_RESULTS,
    LIST_NAMESPACES_MAX_RESULTS,
    LIST_ONTOLOGIES_MAX_RESULTS,
    LIST_SOURCES_MAX_RESULTS,
    CoaApiClient,
    CoaApiError,
)
from coa_workflow_agents.tools._shared import ROLE_ID, as_list, build_model, clamp, collect_pages, confirmation_code
from coa_workflow_agents.tools.polling import ignore_stale_failure, poll_to_terminal

_ACTIVE = NamespaceStatus.ACTIVE.value
_ARCHIVED = NamespaceStatus.ARCHIVED.value
_DELETING = NamespaceStatus.DELETING.value
_DELETE_FAILED = NamespaceStatus.DELETE_FAILED.value
_GONE = "__gone__"
_ACCESS_REMOVED = "__access_removed__"
_DEFAULT_DELETE_TIMEOUT_S = 1800
# The wait the model asks for is bounded: zero would report a timeout at once, and a huge value raises
# after the delete was sent.
_MAX_WAIT_S = 3600

# namespace.smithy NamespaceName and the free-text members' patterns: the
# display name allows no control characters, the description allows tab,
# newline and carriage return.
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]")
_DISPLAY_NAME_MAX = 256
_DESCRIPTION_MAX = 1024
_DISPLAY_NAME_BAD = re.compile(r"[<>\x00-\x1f\x7f]")
_DESCRIPTION_BAD = re.compile(r"[<>\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# LanguageTag length bounds; COA canonicalizes and validates the tag itself.
_LANGUAGE_LEN = (2, 64)


def _namespace(resp: dict[str, Any]) -> dict[str, Any]:
    ns = resp.get("namespace")
    return ns if isinstance(ns, dict) else {}


def _confirmation_code(namespace_id: str, name: str, status: Any, contents: dict[str, int | None]) -> str:
    """Short code binding an ``apply=True`` delete to a preview of the same namespace and contents."""
    canonical = json.dumps(["delete-namespace", namespace_id, name, status, sorted(contents.items())])
    return confirmation_code(canonical)


def _check_text(label: str, value: str | None, limit: int, bad: re.Pattern[str]) -> None:
    if value is not None and (len(value) > limit or bad.search(value)):
        raise ValueError(f"{label} must be at most {limit} characters, without '<', '>' or control characters")


def build_admin_tools(client: CoaApiClient, namespace_id: str) -> list[AgentTool]:
    """Build the AdminAgent's tool set, bound to one namespace + API client.

    The namespace is always the one the caller named in ``run_workflow``.
    """

    def count(fetch: Any, *keys: str) -> int | None:
        """Item count of a list endpoint, or None when it can't be read (shown, not fatal)."""
        try:
            return len(collect_pages(fetch, *keys))
        except (CoaApiError, OSError):
            return None

    def contents() -> dict[str, int | None]:
        return {
            "sources": count(
                lambda tok: client.list_sources(namespace_id, next_token=tok, max_results=LIST_SOURCES_MAX_RESULTS),
                "sources",
            ),
            "ontologies": count(
                lambda tok: client.list_ontologies(
                    namespace_id, next_token=tok, max_results=LIST_ONTOLOGIES_MAX_RESULTS
                ),
                "ontologies",
            ),
            "metrics": count(
                lambda tok: client.list_metrics(namespace_id, next_token=tok, max_results=LIST_METRICS_MAX_RESULTS),
                "models",
                "metrics",  # a COA before 0.4.0 answers this member only
            ),
        }

    def current_status() -> str | None:
        """The namespace's status now, or None when it can't be read (or COA no longer has it)."""
        try:
            return _namespace(client.get_namespace(namespace_id)).get("status")
        except (CoaApiError, OSError):
            return None

    def refusal(exc: CoaApiError, archived_first: bool) -> dict[str, Any]:
        """A 409 from DeleteNamespace, with a note that matches the namespace's state now."""
        try:
            detail = json.loads(exc.body)
        except ValueError:
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        blockers = as_list(detail.get("blockers"))
        now = current_status()
        if now == _ARCHIVED:
            note = (
                "The namespace is ARCHIVED and was not deleted"
                + (" (this call archived it)" if archived_first else "")
                + "; reactivate_namespace undoes the archive."
            )
        elif now == _DELETE_FAILED:
            note = "The namespace stays DELETE_FAILED; once the blockers finish, preview and apply again."
        elif now is None:
            note = (
                "The delete was refused and the status could not be read"
                + (" (this call archived it)" if archived_first else "")
                + ": check get_namespace, or ask a platform-admin."
            )
        else:
            note = f"The namespace was not deleted; its status is {now!r}."
        result: dict[str, Any] = {
            "error": "blocked" if blockers else "refused",
            "errors": [str(detail.get("message") or exc.body[:300])],
            "status": now,
            "archivedByThisCall": archived_first,
            "note": note,
        }
        if blockers:
            result["blockers"] = blockers
        return result

    @tool
    def get_namespace() -> dict[str, Any]:
        """Get this run's namespace (``GetNamespace``, read-only).

        Two read-only, system-derived fields matter when onboarding sources:

        - ``datasourceExternalId``: the STS ExternalId COA presents when it
          assumes a cross-account role onboarded into this namespace. Any
          role given as a source's ``crossAccountRoleArn`` MUST condition its
          trust policy on exactly this value (``sts:ExternalId``); COA
          refuses to assume a role without it. Give it to whoever writes the
          role's trust policy.
        - ``athenaWorkgroupName``: the Athena workgroup to use when querying
          this namespace's sources through Athena federation. Null when COA
          could not confirm the workgroup; federated Athena queries then do
          not work until the namespace is re-created.

        ``vkgHealth`` (``HEALTHY``, ``DEGRADED``, ``UNAVAILABLE``,
        ``PROVISIONING``, ``UNKNOWN``) is the namespace's structured-query
        service; ``vkgHealthReason`` explains a non-HEALTHY value.

        Returns:
            ``{namespace: {namespaceId, name, displayName, description, owner,
            status, language, sourceCount, createdAt, updatedAt,
            dataZoneProjectId?, athenaWorkgroupName?, datasourceExternalId?,
            vkgHealth?, vkgHealthReason?}}``.
        """
        return client.get_namespace(namespace_id)

    @tool
    def list_namespaces() -> dict[str, Any]:
        """List the namespaces the caller can see (``ListNamespaces``, read-only; every page).

        COA lists only namespaces where the caller holds a role, or every one
        for a platform role; every status is included (ARCHIVED, DELETING,
        DELETE_FAILED).

        Returns:
            ``{namespaces: [{namespaceId, name, displayName, status, language,
            sourceCount, createdAt, updatedAt}], count}``.
        """
        rows = collect_pages(
            lambda tok: client.list_namespaces(next_token=tok, max_results=LIST_NAMESPACES_MAX_RESULTS), "namespaces"
        )
        return {"namespaces": rows, "count": len(rows)}

    @tool
    def create_namespace(
        name: str,
        owner: str,
        display_name: str | None = None,
        description: str | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Create a COA namespace (``CreateNamespace``). Needs a platform role.

        Synchronous: COA creates the namespace's DataZone project and Athena
        workgroup and makes ``owner`` its namespace-owner. The new namespace is
        not this run's: to work in it, call ``run_workflow`` again with its
        ``namespaceId`` as ``namespace_id``.

        Args:
            name: 3-64 characters: lowercase letters, digits and ``-``, not
                starting or ending with ``-``. Unique; 409 if taken.
            owner: Email of the user who becomes namespace-owner.
            display_name: Optional label (at most 256 characters).
            description: Optional (at most 1024 characters).
            language: Optional BCP 47 tag (default ``en``) for the namespace's
                sources, ontology and knowledge graph; COA canonicalizes it
                (``pt-br`` -> ``pt-BR``) and rejects an invalid tag. It cannot
                change later.

        Returns:
            ``{namespace: {namespaceId, name, status: "ACTIVE", ...}}``.

        Raises:
            ValueError: a bad name, owner or text field, before any call to COA.
        """
        if not _NAME.fullmatch(name or ""):
            raise ValueError("name must be 3-64 lowercase letters, digits or '-', not starting or ending with '-'")
        if not isinstance(owner, str) or "@" not in owner or not 6 <= len(owner.strip()) <= 254:
            raise ValueError("owner must be the owner's email address")
        _check_text("display_name", display_name, _DISPLAY_NAME_MAX, _DISPLAY_NAME_BAD)
        _check_text("description", description, _DESCRIPTION_MAX, _DESCRIPTION_BAD)
        if language is not None and not _LANGUAGE_LEN[0] <= len(language.strip()) <= _LANGUAGE_LEN[1]:
            raise ValueError("language must be a BCP 47 tag such as 'en' or 'pt-BR'")
        body: dict[str, Any] = {"name": name, "owner": owner.strip()}
        for key, value in (("displayName", display_name), ("description", description), ("language", language)):
            if value:
                body[key] = value
        # A fresh token per tool call: the transport retry reuses it, so a lost
        # response replays the create instead of failing with "name taken".
        request = build_model(CreateNamespaceRequestContent, "create_namespace", **body)
        return client.create_namespace(request, client_token=str(uuid.uuid4()))

    @tool
    def update_namespace(display_name: str | None = None, description: str | None = None) -> dict[str, Any]:
        """Change this run's namespace's display name and/or description (``UpdateNamespace``).

        Only these two fields can change; name, owner and language cannot.
        ``""`` clears a field. COA refuses it while the namespace is not ACTIVE.

        Args:
            display_name: New display name (``""`` clears it).
            description: New description (``""`` clears it).

        Returns:
            ``{namespace: {...}, previous: {displayName, description}}``.

        Raises:
            ValueError: no field given, or a field too long or containing
                ``<``, ``>`` or control characters (the description may hold
                tab and newline), before any call to COA.
        """
        if display_name is None and description is None:
            raise ValueError("pass display_name and/or description")
        _check_text("display_name", display_name, _DISPLAY_NAME_MAX, _DISPLAY_NAME_BAD)
        _check_text("description", description, _DESCRIPTION_MAX, _DESCRIPTION_BAD)
        before = _namespace(client.get_namespace(namespace_id))
        body = {k: v for k, v in (("displayName", display_name), ("description", description)) if v is not None}
        result = client.update_namespace(namespace_id, body)
        return {**result, "previous": {k: before.get(k) for k in ("displayName", "description")}}

    def set_status(target: str) -> dict[str, Any]:
        current = _namespace(client.get_namespace(namespace_id)).get("status")
        if current == target:
            return {"namespaceId": namespace_id, "status": target, "changed": False}
        return {**client.update_namespace_status(namespace_id, target), "previous": current, "changed": True}

    @tool
    def archive_namespace() -> dict[str, Any]:
        """Archive this run's namespace (``UpdateNamespaceStatus`` to ARCHIVED). Reversible.

        While ARCHIVED, COA refuses every change in the namespace for every
        role (sources, ontologies, metrics, grants, namespace edits) except
        reactivating and deleting it; reads and queries still work.
        ``reactivate_namespace`` undoes it. Only an ACTIVE
        namespace can be archived; an ARCHIVED one is reported unchanged.

        Returns:
            ``{namespace: {...}, previous, changed: True}``, or
            ``{namespaceId, status: "ARCHIVED", changed: False}``.
        """
        return set_status(_ARCHIVED)

    @tool
    def reactivate_namespace() -> dict[str, Any]:
        """Reactivate this run's ARCHIVED namespace (``UpdateNamespaceStatus`` to ACTIVE).

        A DELETING or DELETE_FAILED namespace cannot be reactivated (COA 409).

        Returns:
            ``{namespace: {...}, previous, changed: True}``, or
            ``{namespaceId, status: "ACTIVE", changed: False}``.
        """
        return set_status(_ACTIVE)

    @tool
    def delete_namespace(
        apply: bool = False,
        confirmation_code: str | None = None,
        timeout_seconds: int = _DEFAULT_DELETE_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Delete this run's namespace PERMANENTLY: DRY RUN unless ``apply=True``.

        COA removes everything in it: sources and their catalog data, metrics,
        ontologies and proposals, every grant and role, the DataZone project
        and the Athena workgroup. It cannot be undone, and the name becomes
        free for reuse. Always call it first with ``apply=False`` and show the
        caller the preview; it returns a ``confirmationCode``. ``apply=True``
        needs that code. It then archives the namespace if it is ACTIVE,
        starts the delete and waits until COA no longer has the namespace.

        Args:
            apply: ``False`` (default) = preview only; ``True`` = delete.
            confirmation_code: The ``confirmationCode`` from the preview.
            timeout_seconds: Give up waiting after this long (bounded to 1-3600
                seconds); the delete keeps running in COA.

        Returns:
            Dry run: ``{dryRun: True, namespace: {...}, contents: {sources,
            ontologies, metrics}, willArchiveFirst, confirmationCode, note}``;
            a count is ``null`` when COA refused that read.
            The code also binds the status and the counts: if either changed,
            the apply is refused and a fresh preview is needed.
            Applied: ``{dryRun: False, deleted: True, namespaceId, archivedFirst}``;
            ``deleted: None`` and ``confirmed: False`` when COA refused the
            status read with 403 (most likely the delete removed the caller's
            own access), so its end could not be read.
            Already gone: ``{deleted: False, alreadyGone: True, namespaceId}``.
            Confirmation mismatch: ``{error: "confirmation", errors}``, nothing
            changed. Other refusals: ``{error: "refused" | "blocked" |
            "partial", errors, blockers?, status, note}``. ``status`` is the
            namespace's state afterwards (``null`` when it could not be read);
            ``partial`` means this call archived the namespace and the delete
            then failed.

        Raises:
            RuntimeError: COA's delete pipeline failed (status DELETE_FAILED;
                preview and apply again to retry) or the wait timed out.
        """
        timeout_seconds = clamp(timeout_seconds, 1, _MAX_WAIT_S)
        try:
            record = _namespace(client.get_namespace(namespace_id))
        except CoaApiError as exc:
            if exc.status_code != 404:
                raise
            return {"dryRun": not apply, "deleted": False, "alreadyGone": True, "namespaceId": namespace_id}
        name = str(record.get("name") or "")
        status = record.get("status")
        counts = contents()
        code = _confirmation_code(namespace_id, name, status, counts)
        if not apply:
            return {
                "dryRun": True,
                "namespace": {
                    k: record.get(k) for k in ("namespaceId", "name", "displayName", "status", "owner", "createdAt")
                },
                "contents": counts,
                "willArchiveFirst": status == _ACTIVE,
                "confirmationCode": code,
                "note": (
                    "Nothing was changed. Deleting is permanent and removes everything in the namespace, "
                    "including anything a null count could not show. "
                    "To delete, call again with apply=True and this confirmationCode."
                ),
            }
        if confirmation_code != code:
            return {
                "error": "confirmation",
                "errors": [
                    "apply=True needs the confirmationCode from a fresh dry run of this namespace "
                    "(the code changes when its status or contents change)"
                ],
            }
        if status not in (_ACTIVE, _ARCHIVED, _DELETING, _DELETE_FAILED):
            return {
                "error": "refused",
                "status": status,
                "errors": [f"namespace status is {status!r}; it cannot be deleted"],
                "note": "Nothing was changed.",
            }

        archived_first = status == _ACTIVE
        if archived_first:
            client.update_namespace_status(namespace_id, _ARCHIVED)
        if status != _DELETING:
            try:
                client.delete_namespace(namespace_id)
            except (CoaApiError, OSError) as exc:  # OSError covers requests' transport errors
                if isinstance(exc, CoaApiError) and exc.status_code == 409:
                    return refusal(exc, archived_first)
                if not archived_first:
                    raise
                # A timeout or 5xx can follow a delete COA accepted: report the status it has now.
                now = current_status()
                if now == _ARCHIVED:
                    note = (
                        "This call ARCHIVED the namespace, then COA failed to start the delete. It is still "
                        "ARCHIVED (no changes allowed): preview and apply again to retry, or "
                        "reactivate_namespace to undo the archive."
                    )
                elif now is None:
                    note = (
                        "This call ARCHIVED the namespace, then the delete call failed, and the status could not "
                        "be read (or COA no longer has the namespace): check get_namespace before retrying, or "
                        "ask a platform-admin if it is refused."
                    )
                elif now == _DELETE_FAILED:
                    note = (
                        "This call ARCHIVED the namespace, then the delete call failed, and COA now reports "
                        "DELETE_FAILED: preview and apply again to retry."
                    )
                else:
                    note = (
                        f"This call ARCHIVED the namespace, then the delete call failed, and COA now reports "
                        f"status {now!r}: the delete may be running. Preview and apply again to follow it."
                    )
                return {
                    "error": "partial",
                    "errors": [f"{type(exc).__name__}: {str(exc)[:300]}"],
                    "status": now,
                    "note": note,
                }

        def fetch() -> dict[str, Any]:
            try:
                return _namespace(client.get_namespace(namespace_id))
            except CoaApiError as exc:
                if exc.status_code == 404:
                    return {"status": _GONE}
                # COA's delete removes every grant in the namespace before it
                # removes the namespace: a caller whose only role was there
                # loses read access to it mid-delete.
                if exc.status_code == 403:
                    return {"status": _ACCESS_REMOVED}
                raise

        final = poll_to_terminal(
            f"namespace {namespace_id} delete",
            fetch,
            operation="namespace_delete",
            is_terminal=lambda r: r.get("status") in (_GONE, _ACCESS_REMOVED),
            # A retry from DELETE_FAILED: the first reads can still show the
            # old failure before COA marks the namespace DELETING.
            is_failure=ignore_stale_failure(
                lambda r: r.get("status") == _DELETE_FAILED, started_in_failure=status == _DELETE_FAILED
            ),
            timeout_s=float(timeout_seconds),
        )
        unconfirmed = final.get("status") == _ACCESS_REMOVED
        result: dict[str, Any] = {
            "dryRun": False,
            # A 403 is the likely end of the delete, but COA also answers it when it cannot check the role.
            "deleted": None if unconfirmed else True,
            "namespaceId": namespace_id,
            "archivedFirst": archived_first,
        }
        if unconfirmed:
            result["confirmed"] = False
            result["note"] = (
                "COA refused the read of this namespace (403), most likely because the delete removed your "
                "access, so its end could not be read. A platform-admin can confirm whether it is gone, still "
                "deleting or DELETE_FAILED."
            )
        return result

    @tool
    def get_system_health() -> dict[str, Any]:
        """Check COA's health (``HealthCheck`` + ``GetSystemHealth``, read-only).

        Returns:
            ``{api: {status}, system: {status: ok|degraded, dynamodb,
            neptuneKg, opensearch, ontologyInduction}}``. ``degraded`` when any
            component is not ``ok`` (``not_configured`` counts as degraded).
        """
        return {"api": client.health_check(), "system": client.get_system_health()}

    @tool
    def list_roles() -> dict[str, Any]:
        """List the roles that can be granted (``ListPlatformRoles`` + ``ListNamespaceRoles``, read-only).

        Returns:
            ``{platformRoles: [...], namespaceRoles: [...]}``; each role has
            ``roleId``, ``name``, ``description``, ``scope``, ``isBuiltIn``.
            Use ``roleId`` (not ``name``) in grants.
        """
        return {
            "platformRoles": as_list(client.list_platform_roles().get("roles")),
            "namespaceRoles": as_list(client.list_namespace_roles(namespace_id).get("roles")),
        }

    @tool
    def get_role(role_id: str) -> dict[str, Any]:
        """Get one of this namespace's roles with its Cedar policy (``GetNamespaceRole``, read-only).

        Args:
            role_id: e.g. ``namespace-owner``, ``data-steward``, ``data-analyst``.

        Returns:
            ``{role: {roleId, name, description, scope, isBuiltIn, cedarPolicy}}``.

        Raises:
            ValueError: a malformed ``role_id``, before any call to COA.
        """
        if not isinstance(role_id, str) or not ROLE_ID.fullmatch(role_id):
            raise ValueError("role_id must be 1-128 letters, digits, '_' or '-'")
        return client.get_namespace_role(namespace_id, role_id)

    return [
        get_namespace,
        list_namespaces,
        create_namespace,
        update_namespace,
        archive_namespace,
        reactivate_namespace,
        delete_namespace,
        get_system_health,
        list_roles,
        get_role,
    ]


# Every tool that changes COA namespaces. delete_namespace is listed even though
# its default is a dry run: the gate authorizes the tool, and its
# confirmationCode makes the delete itself require a prior preview.
MUTATING_TOOL_NAMES = frozenset(
    {
        "create_namespace",
        "update_namespace",
        "archive_namespace",
        "reactivate_namespace",
        "delete_namespace",
    }
)
