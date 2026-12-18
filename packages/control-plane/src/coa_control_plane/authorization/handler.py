# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""API Gateway custom Lambda authorizer handler.

Validates bearer tokens (JWT for humans, Agent Access Tokens for agents),
resolves roles from DynamoDB, evaluates Cedar policies, and returns an
IAM policy document with forwarded authorization context.

The API Gateway authorizer result cache is disabled (``authorizerResultTtl``
is 0), so every request reaches this handler. To keep that off the
ResourceRoleMappings GSI, resolved roles are cached in-process, guarded by
two independent bounds: the version counter in the CacheInvalidation table
(bumped by ``stream_handler`` on any grant change, so a revocation takes
effect within seconds) and a per-entry max age, so staleness stays bounded
even if the stream or the counter read is broken.

Schema-visibility flags (``canViewSource`` / ``canViewOntology`` /
``viewSourceNamespaces``, defined in :mod:`coa_authorization.schema_visibility`)
are added to the context of an allowed ``readMetric`` or grant-listing request.
Role policies are loaded once per invocation and that one policy text serves the
main decision and every flag; each flag fails closed. The grant handlers treat a
missing key as "withhold", so on grant-listing routes the key is always emitted:
in dev mode without a roles table it carries the withholding value (``"false"``
/ ``""``), as a Cedar-disabled serve would. Deployed metric reads withhold schema when those flags are absent.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import structlog
from coa_authorization.namespace_lifecycle import MUTATING_ACTIONS as _MUTATING_ACTIONS
from coa_authorization.policy_evaluator import evaluate, evaluate_batch
from coa_authorization.schema_visibility import (
    CAN_VIEW_ONTOLOGY,
    CAN_VIEW_SOURCE,
    VIEW_ONTOLOGY_ACTION,
    VIEW_SOURCE_ACTION,
    VIEW_SOURCE_NAMESPACES,
    SchemaVisibility,
    to_authorizer_flags,
    to_namespace_list,
)
from coa_common import sanitize_principal_key, sync_boto_config
from coa_common.auth import (
    TokenAuthorizer,
    TokenValidationResult,
    build_token_authorizer,
)
from coa_common.dao import DynamoDBDAO
from coa_common.dao.base import QueryParams

from coa_control_plane.authorization.metrics import emit_authorization_deny, emit_authorizer_error

logger = structlog.get_logger(__name__)

EXECUTE_API_ACTION = "execute-api:Invoke"

# ---------------------------------------------------------------------------
# Mutating actions blocked while a namespace is ARCHIVED
# ---------------------------------------------------------------------------
# An ARCHIVED namespace is frozen (data retained for audit, no management).
# These Cedar actions are the mutating operations that must be denied while a
# namespace is ARCHIVED. The actual deny is enforced by the archived-namespace
# mutation guard (a ``forbid`` folded into ``default.cedar``, which is always
# loaded) — this set decides when the authorizer fetches namespace status and
# populates ``context.namespaceStatus`` so the guard can fire. Reads/queries
# are intentionally excluded (queries remain allowed on ARCHIVED namespaces),
# as are the lifecycle actions needed to recover an archived namespace
# (``setNamespaceStatus``, ``deleteNamespace``).


_token_authorizer: TokenAuthorizer | None = None


def _get_token_authorizer() -> TokenAuthorizer:
    global _token_authorizer  # noqa: PLW0603
    if _token_authorizer is not None:
        return _token_authorizer

    _token_authorizer = build_token_authorizer(
        issuer=os.environ["JWKS_ISSUER"],
        region=os.environ["AWS_REGION"],
        client_id=os.environ.get("CLIENT_ID"),
        jwks_uri=os.environ.get("JWKS_URI") or None,
        group_claim_name=os.environ.get("GROUP_CLAIM_NAME", "groups"),
    )
    return _token_authorizer


_cache_invalidation_dao: DynamoDBDAO | None = None
_local_cache_version: int = 0
# principal cache key -> (expires_at_monotonic, global_roles, resource_roles).
# The expiry is carried in the entry itself so there is one structure to clear
# and no second dict to keep in sync.
_roles_cache: dict[tuple[str, tuple[str, ...]], tuple[float, list[str], list[dict[str, str]]]] = {}

# Backstop bounds on the in-process role cache. The stream-driven version
# counter is the primary invalidation path; these cap the damage when it is
# unavailable (stream throttled, DLQ'd record, CacheInvalidation read failing)
# instead of letting a warm container serve revoked roles indefinitely.
_ROLES_CACHE_TTL_DEFAULT_SECONDS = 60.0


def _parse_ttl_seconds() -> float:
    """Parse the cache TTL from the environment, failing soft to the default.

    A malformed value (e.g. ``"60s"``) must not raise at import time — that
    crashes the authorizer Lambda on cold start and denies every request. Fall
    back to the default and log instead.
    """
    raw = os.environ.get("ROLES_CACHE_TTL_SECONDS")
    if raw is None:
        return _ROLES_CACHE_TTL_DEFAULT_SECONDS
    try:
        return float(raw)
    except ValueError:
        logger.warning(
            "Invalid ROLES_CACHE_TTL_SECONDS, using default",
            value=raw,
            default=_ROLES_CACHE_TTL_DEFAULT_SECONDS,
        )
        return _ROLES_CACHE_TTL_DEFAULT_SECONDS


_ROLES_CACHE_TTL_SECONDS = _parse_ttl_seconds()
_ROLES_CACHE_MAX_ENTRIES = 1000


def _get_cache_invalidation_dao() -> DynamoDBDAO | None:
    global _cache_invalidation_dao  # noqa: PLW0603
    if _cache_invalidation_dao is not None:
        return _cache_invalidation_dao
    table = os.environ.get("CACHE_INVALIDATION_TABLE_NAME")
    if not table:
        return None
    # The authorizer runs on every gated request (result caching is disabled).
    # Fail fast instead of inheriting the DAO's 30-second/three-attempt default.
    _cache_invalidation_dao = DynamoDBDAO(table, region=os.environ["AWS_REGION"], config=sync_boto_config())
    return _cache_invalidation_dao


def _check_cache_version() -> None:
    """Clear local role cache if the remote version counter has been bumped."""
    global _local_cache_version  # noqa: PLW0603
    dao = _get_cache_invalidation_dao()
    if dao is None:
        return
    try:
        item = dao.get({"PK": "CACHE_VERSION", "SK": "CURRENT"})
        remote_version = int(item.get("version", 0)) if item else 0
        if remote_version > _local_cache_version:
            _roles_cache.clear()
            _local_cache_version = remote_version
            logger.info("Role cache cleared", remote_version=remote_version)
    except Exception:
        logger.warning("Failed to check cache version, proceeding with stale cache")


_namespaces_dao: DynamoDBDAO | None = None

# Recognized namespace lifecycle values. Used only for defense-in-depth logging
# of unexpected/corrupt status values — the guard itself matches the exact
# string "ARCHIVED", so an unrecognized value can never relax enforcement.
# Defined locally (mirrors the Smithy ``NamespaceStatus`` enum) to keep the
# authorizer bundle lightweight — it intentionally does not depend on the
# generated server-models package. Keep in sync with namespace.smithy.
_VALID_NAMESPACE_STATUSES: frozenset[str] = frozenset({"ACTIVE", "ARCHIVED", "DELETING", "DELETED", "DELETE_FAILED"})


def _get_namespaces_dao() -> DynamoDBDAO:
    """Return the Namespaces-table DAO, raising if it cannot be configured.

    The ARCHIVED mutation guard depends on this lookup, so a missing
    ``NAMESPACES_TABLE_NAME`` / ``AWS_REGION`` must NOT silently disable the
    guard — that would fail *open* and allow mutations on archived namespaces.
    We raise instead so the caller denies the request (fail-closed).
    """
    global _namespaces_dao  # noqa: PLW0603
    if _namespaces_dao is not None:
        return _namespaces_dao
    table = os.environ.get("NAMESPACES_TABLE_NAME")
    region = os.environ.get("AWS_REGION")
    if not table or not region:
        raise RuntimeError(
            "NAMESPACES_TABLE_NAME and AWS_REGION must be configured to evaluate the ARCHIVED namespace mutation guard"
        )
    # Same synchronous-authorizer rationale as _get_cache_invalidation_dao above.
    _namespaces_dao = DynamoDBDAO(table, region=region, config=sync_boto_config())
    return _namespaces_dao


def _get_namespace_status(namespace_id: str) -> str | None:
    """Return the namespace status, or ``None`` only when the record is absent.

    Raises on missing configuration or a DynamoDB failure so the caller fails
    closed. Never cached, so archiving takes effect on the next request.
    """
    dao = _get_namespaces_dao()  # raises (fail-closed) if misconfigured
    item = dao.get({"PK": f"NS#{namespace_id}", "SK": "METADATA"})
    if not item:
        return None
    status = item.get("status")
    if status is not None and status not in _VALID_NAMESPACE_STATUSES:
        # Defense-in-depth: a corrupt/unknown status cannot weaken the guard
        # (it only matches "ARCHIVED"), but we surface it so data issues are
        # visible rather than silent.
        logger.warning("Unrecognized namespace status", namespace_id=namespace_id, status=status)
    return status


def _build_policy(
    principal_id: str,
    effect: str,
    method_arn: str,
    context: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "principalId": principal_id,
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Action": EXECUTE_API_ACTION,
                    "Effect": effect,
                    "Resource": method_arn,
                }
            ],
        },
        "context": context or {},
    }


def _resolve_roles(
    principal_id: str,
    groups: list[str],
    dao: DynamoDBDAO,
) -> tuple[list[str], list[dict[str, str]]]:
    """Resolve global and resource-scoped roles for a principal.

    Queries the PrincipalIndex GSI on the ResourceRoleMappings table for:
    1. Direct user grants (principalKey = ``USER#<email>``)
    2. Group-based grants (principalKey = ``GROUP#<group>``) for each IdP group

    Returns (global_roles, resource_roles) where resource_roles is a list of
    dicts with ``role`` and ``resourceUID`` keys for Cedar evaluation.
    """
    cache_key = (principal_id, tuple(sorted(groups)))
    cached = _roles_cache.get(cache_key)
    if cached is not None:
        expires_at, cached_global, cached_resource = cached
        if time.monotonic() < expires_at:
            return cached_global, cached_resource
        del _roles_cache[cache_key]

    global_roles: list[str] = []
    resource_roles: list[dict[str, str]] = []

    # Build list of principal keys to query
    principal_keys = [f"User::{sanitize_principal_key(principal_id)}"]
    principal_keys.extend(f"Group::{sanitize_principal_key(g)}" for g in groups)

    for pk in principal_keys:
        # query_all, not query: one query returns a single 1 MB page and would
        # silently drop roles on later pages.
        items = dao.query_all(
            QueryParams(
                key_condition="#pk = :pk",
                expression_values={":pk": pk},
                expression_names={"#pk": "principalKey"},
                index_name="PrincipalIndex",
            )
        )
        for item in items:
            role = item.get("role", "")
            resource_id = item.get("resourceId", "")
            if resource_id == "GLOBAL" and role:
                global_roles.append(role)
            elif resource_id and role:
                resource_roles.append({"role": role, "resourceUID": resource_id})

    # At the cap, evict the oldest entries rather than flushing everything, so a
    # burst does not hit the PrincipalIndex GSI all at once. Not true LRU.
    if len(_roles_cache) >= _ROLES_CACHE_MAX_ENTRIES:
        evict_count = max(1, _ROLES_CACHE_MAX_ENTRIES // 10)
        for stale_key in list(_roles_cache)[:evict_count]:
            del _roles_cache[stale_key]
        logger.info(
            "Role cache size cap reached, evicted oldest entries",
            cap=_ROLES_CACHE_MAX_ENTRIES,
            evicted=evict_count,
        )
    _roles_cache[cache_key] = (
        time.monotonic() + _ROLES_CACHE_TTL_SECONDS,
        global_roles,
        resource_roles,
    )
    return global_roles, resource_roles


# Routes whose downstream handler withholds grant overrides by schema visibility.
# The same kind of constant for both, so the membership checks read alike.
_GRANT_LIST_ROUTES: frozenset[tuple[str, str]] = frozenset({("GET", "/namespaces/{namespaceId}/grants")})
_PRINCIPAL_GRANTS_ROUTES: frozenset[tuple[str, str]] = frozenset({("GET", "/principals/{principalId}/grants")})


def _load_role_policies(
    global_roles: list[str],
    resource_roles: list[dict[str, str]],
    roles_dao: DynamoDBDAO,
) -> str:
    """Load the Cedar policy text for the principal's roles (plus ``default``).

    The policy set depends only on the roles, never on the resource, so one load
    per authorizer invocation serves the main decision and every schema-visibility
    check. Returns ``""`` when no policy is found (every evaluation then denies).
    Raises on a DynamoDB error so the caller fails closed.
    """
    policy_texts: list[str] = []

    # Collect Cedar policies from Roles table for each resolved role + default
    role_ids = {"default"}  # always include the default policy (PK=GLOBAL, SK=ROLE#default)
    role_ids.update(global_roles)
    role_ids.update(r["role"] for r in resource_roles)

    for role_id in role_ids:
        for pk in ("GLOBAL", "NAMESPACE_TEMPLATE"):
            item = roles_dao.get({"PK": pk, "SK": f"ROLE#{role_id}"})
            if item and item.get("cedarPolicy"):
                policy_texts.append(item["cedarPolicy"])
                break

    return "\n".join(policy_texts)


def _safe_allowed(
    policies: str,
    checks: list[tuple[str, str, str]],
    *,
    principal_id: str,
    global_roles: list[str],
    resource_roles: list[dict[str, str]],
) -> list[bool]:
    """Evaluate schema-visibility ``(action, resource_type, resource_id)`` checks, fail-closed.

    One Cedar batch over the already-loaded policy text, so it is parsed once. Any
    error withholds every check and is logged, so an outage is not mistaken for a
    real deny. Same resource convention as :func:`_evaluate_cedar`
    (``namespace`` = resource id).
    """
    if not policies or not checks:
        return [False] * len(checks)
    try:
        results = evaluate_batch(policies, principal_id, checks, global_roles, resource_roles)
        return [bool(r.allowed) for r in results]
    except Exception:
        logger.exception("Schema visibility evaluation failed; withholding", check_count=len(checks))
        return [False] * len(checks)


def _view_source_namespaces(
    policies: str,
    principal_id: str,
    global_roles: list[str],
    resource_roles: list[dict[str, str]],
) -> str:
    """Namespaces where the caller holds ``viewSource``, comma-separated.

    Includes ``*`` for a platform-wide grant. Every check fails closed (omitted).
    """
    candidates = sorted({r.get("resourceUID", "") for r in resource_roles if r.get("resourceUID")} | {"*"})
    decisions = _safe_allowed(
        policies,
        [(VIEW_SOURCE_ACTION, "Source", ns) for ns in candidates],
        principal_id=principal_id,
        global_roles=global_roles,
        resource_roles=resource_roles,
    )
    return to_namespace_list(ns for ns, ok in zip(candidates, decisions, strict=True) if ok)


def _schema_visibility_context(
    policies: str,
    principal_id: str,
    namespace_id: str,
    global_roles: list[str],
    resource_roles: list[dict[str, str]],
    *,
    include_ontology: bool = True,
) -> dict[str, str]:
    """``canViewSource`` (and ``canViewOntology``) for the caller on the namespace, fail-closed.

    Evaluated the same way the control-plane source and ontology reads are
    (``viewSource`` on ``Source``, ``viewOntology`` on ``Ontology``, resource id =
    namespace). Any evaluation error yields ``"false"``. Grant listings read only
    ``canViewSource``, so they pass ``include_ontology=False``.
    """
    checks = [(VIEW_SOURCE_ACTION, "Source", namespace_id)]
    if include_ontology:
        checks.append((VIEW_ONTOLOGY_ACTION, "Ontology", namespace_id))
    decisions = _safe_allowed(
        policies, checks, principal_id=principal_id, global_roles=global_roles, resource_roles=resource_roles
    )
    flags = to_authorizer_flags(SchemaVisibility(source=decisions[0], ontology=include_ontology and decisions[-1]))
    if not include_ontology:
        del flags[CAN_VIEW_ONTOLOGY]
    return flags


def _withheld_schema_context(route: tuple[str, str]) -> dict[str, str]:
    """Explicit withholding flags for a request allowed without Cedar (dev mode, no roles table).

    Grant-list routes emit explicit withholding values. Deployed metric routes
    withhold schema when both flags are absent.
    """
    if route in _GRANT_LIST_ROUTES:
        return {CAN_VIEW_SOURCE: "false"}
    if route in _PRINCIPAL_GRANTS_ROUTES:
        return {VIEW_SOURCE_NAMESPACES: ""}
    return {}


def _evaluate_cedar(
    *,
    policies: str,
    principal_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    global_roles: list[str],
    resource_roles: list[dict[str, str]],
    context: dict[str, str] | None = None,
) -> bool:
    """Evaluate one request against already-loaded policy text (see :func:`_load_role_policies`)."""
    if not policies:
        return False
    # Namespace-scoped policies (data-steward, data-analyst) match on the
    # resource's ``namespace`` attribute, while owner/maintainer/view policies
    # match on the resource ``id``. For every namespace-scoped route the mapped
    # ``resource_id`` IS the namespace id, so we populate ``namespace`` with it
    # too — otherwise ``resource.namespace`` is unset and the steward/analyst
    # policies never match (they would fail closed in production even though the
    # principal holds a valid namespace role). Platform routes use ``"*"`` which
    # no namespace-scoped role can satisfy, preserving platform-admin-only access.
    result = evaluate(
        policies=policies,
        user_id=principal_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        global_roles=global_roles,
        resource_roles=resource_roles,
        resource_attrs={"namespace": resource_id},
        context=context,
    )
    return result.allowed


# Maps (API GW resource template, HTTP method) → (Cedar action, Cedar resource type)
# See docs/authz-access-matrix.md for the full role × action permission matrix.
#
# Route conventions:
#   - Hyphenated paths (e.g., /data-sources) match the Smithy model resource names.
#   - Cedar actions follow the pattern: list, view*, manage*, delete*, grant*, query, search*.
#   - Resource type determines which Cedar entity the policy evaluates against.
_PATH_MAPPING: dict[str, dict[str, tuple[str, str]]] = {
    # ── Namespace management ───────────────────────────────────────────
    "/namespaces": {
        "GET": ("list", "Namespace"),
        "POST": ("manageNamespace", "Namespace"),
    },
    "/namespaces/{namespaceId}": {
        "GET": ("viewNamespace", "Namespace"),
        "PUT": ("manageNamespace", "Namespace"),
        "DELETE": ("deleteNamespace", "Namespace"),
    },
    "/namespaces/{namespaceId}/status": {
        "PATCH": ("setNamespaceStatus", "Namespace"),
    },
    # ── Role management (read-only) ────────────────────────────────────
    "/roles": {
        "GET": ("list", "Namespace"),
    },
    "/namespaces/{namespaceId}/roles": {
        "GET": ("viewNamespace", "Namespace"),
    },
    "/namespaces/{namespaceId}/roles/{roleId}": {
        "GET": ("viewNamespace", "Namespace"),
    },
    # ── Namespace-scoped grants ────────────────────────────────────────
    "/namespaces/{namespaceId}/grants": {
        "GET": ("viewNamespace", "Namespace"),
        "POST": ("grantPermissions", "Namespace"),
    },
    "/namespaces/{namespaceId}/grants/{grantId}": {
        "DELETE": ("grantPermissions", "Namespace"),
    },
    "/principals/{principalId}/grants": {
        "GET": ("list", "Namespace"),
    },
    # ── Platform-scoped grants ─────────────────────────────────────────
    # Granting/revoking a platform role (platform-admin, platform-viewer)
    # is a global privilege. Mapping create/delete to grantPermissions with
    # resource_id="*" means only platform-admin (global_admin.cedar permits
    # all actions) is allowed — namespace-owner requires a matching
    # resourceUID, which "*" never satisfies. Listing maps to viewNamespace
    # so platform-viewer can also read the grant list.
    "/grants": {
        "GET": ("viewNamespace", "Namespace"),
        "POST": ("grantPermissions", "Namespace"),
    },
    "/grants/{grantId}": {
        "DELETE": ("grantPermissions", "Namespace"),
    },
    # ── Unified sources (database + document) ──────────────────────────
    # Reads → viewNamespace; writes/management → manageSource. The
    # data-steward, namespace-owner, namespace-maintainer, and platform-admin
    # roles hold manageSource; data-analyst and platform-viewer do not.
    # Authorization remains namespace-scoped: the role grant's resourceUID is
    # the namespace, so the evaluated resource id/namespace are the namespaceId.
    "/namespaces/{namespaceId}/sources": {
        "GET": ("viewSource", "Source"),
        "POST": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/upload-urls": {
        "POST": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}": {
        "GET": ("viewSource", "Source"),
        "DELETE": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/rescan": {
        "POST": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/stop": {
        "POST": ("manageSource", "Source"),
    },
    # Automated re-scan triggers: enabling either is a standing instruction to
    # re-scan, so same authority as doing it by hand.
    "/namespaces/{namespaceId}/sources/{sourceId}/rescan-schedule": {
        "PUT": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/event-rescan": {
        "PUT": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/metadata": {
        "PUT": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/tables": {
        "GET": ("viewSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}": {
        "GET": ("viewSource", "Source"),
    },
    # Scan history: list the source's scan + steward-review events, and read one
    # scan job. Both are reads of scan state, so they carry the same authority as
    # the other source reads above.
    "/namespaces/{namespaceId}/sources/{sourceId}/scan": {
        "GET": ("viewSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}": {
        "GET": ("viewSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/approve": {
        "POST": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/reject": {
        "POST": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/review": {
        "PUT": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/metadata": {
        "PATCH": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/review": {
        "PUT": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/metadata": {
        "PATCH": ("manageSource", "Source"),
    },
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keys": {
        "PATCH": ("manageSource", "Source"),
    },
    # Re-scan review: keep (decline) a flagged removal — same authority as review/edit.
    "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keep": {
        "PUT": ("manageSource", "Source"),
    },
    # ── Metric service ─────────────────────────────────────────────────
    # Reads → readMetric; authoring/writes → manageMetric.
    "/namespaces/{namespaceId}/metrics": {
        "GET": ("readMetric", "Metric"),
        "POST": ("manageMetric", "Metric"),
    },
    "/namespaces/{namespaceId}/metrics/{name}": {
        "GET": ("readMetric", "Metric"),
        "PUT": ("manageMetric", "Metric"),
        "DELETE": ("manageMetric", "Metric"),
    },
    "/namespaces/{namespaceId}/metrics/validate": {
        "POST": ("manageMetric", "Metric"),
    },
    "/namespaces/{namespaceId}/bulk-delete-metrics": {
        "POST": ("manageMetric", "Metric"),
    },
    "/namespaces/{namespaceId}/import-osi": {
        "POST": ("manageMetric", "Metric"),
    },
    "/namespaces/{namespaceId}/import-osi/upload-url": {
        "POST": ("manageMetric", "Metric"),
    },
    # OSI export is a full dump of every metric definition (SQL expressions and
    # source tables), and import-job status reports on authoring that names them.
    # Both need source-schema visibility, not just readMetric — a schema-blind
    # data-analyst is denied them (ADR: decompose-viewnamespace-schema-visibility).
    "/namespaces/{namespaceId}/import-jobs/{jobId}": {
        "GET": ("viewSource", "Metric"),
    },
    "/namespaces/{namespaceId}/export-osi": {
        "GET": ("viewSource", "Metric"),
    },
    "/namespaces/{namespaceId}/import-metrics": {
        "POST": ("manageMetric", "Metric"),
    },
    "/namespaces/{namespaceId}/export-metrics": {
        "GET": ("viewSource", "Metric"),
    },
    # EvaluateMetrics and the reads that name its calls are reads; the unified import is authoring.
    "/namespaces/{namespaceId}/evaluate-metrics": {
        "POST": ("readMetric", "Metric"),
    },
    # CompileMetrics shows the statement EvaluateMetrics runs, so it is authorized exactly as EvaluateMetrics.
    "/namespaces/{namespaceId}/evaluate-metrics/compile": {
        "POST": ("readMetric", "Metric"),
    },
    "/namespaces/{namespaceId}/evaluate-metrics/catalog": {
        "GET": ("readMetric", "Metric"),
    },
    "/namespaces/{namespaceId}/segments": {
        "GET": ("readMetric", "Metric"),
    },
    "/namespaces/{namespaceId}/segments/{segmentId}": {
        "GET": ("readMetric", "Metric"),
        "DELETE": ("manageMetric", "Metric"),  # deleting a governed segment is authoring
    },
    # ── Ontology induction ─────────────────────────────────────────────
    # Induction jobs operate on the namespace's Ontology; review of generated
    # changes operates on OntologyProposal resources. Both are gated by
    # manageOntology (writes) / viewNamespace (reads), namespace-scoped.
    "/namespaces/{namespaceId}/induce": {
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/induce/jobs": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/induce/jobs/{jobId}": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/induce/datasources/induced": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/proposals": {
        "GET": ("viewOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}": {
        "GET": ("viewOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/accept": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/cancel": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/validate": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/validate/jobs/{jobId}": {
        "GET": ("viewOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints/jobs/{jobId}": {
        "GET": ("viewOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/compile-constraints": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/upload-url": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/update": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/reject": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    # ── Ontology designer ─────────────────────────────────────────
    # A draft is the proposal's ontology, so reading one is viewOntology like
    # reading the proposal (decomposed from viewNamespace, so a schema-blind role
    # is denied it). Opening a draft and every change to it edit the proposal, so
    # they are manageOntology like the proposal edits above.
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio": {
        "GET": ("viewOntology", "OntologyProposal"),
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/graph": {"GET": ("viewOntology", "OntologyProposal")},
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/term": {"GET": ("viewOntology", "OntologyProposal")},
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/terms": {"GET": ("viewOntology", "OntologyProposal")},
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/history": {"GET": ("viewOntology", "OntologyProposal")},
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/accept-preview": {
        "GET": ("viewOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changes": {"POST": ("manageOntology", "OntologyProposal")},
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/undo": {"POST": ("manageOntology", "OntologyProposal")},
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/redo": {"POST": ("manageOntology", "OntologyProposal")},
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/rebase": {"POST": ("manageOntology", "OntologyProposal")},
    # ── Ontology designer assistant ─────────────────────────────────────
    # Sending a message runs the assistant, and applying or discarding one of its
    # change sets edits the proposal; reading the chat and previewing are ontology
    # reads (viewOntology), as both name the draft's terms.
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/events": {"GET": ("viewOntology", "OntologyProposal")},
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets": {
        "GET": ("viewOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/preview": {
        "GET": ("viewOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/apply": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/changesets/{changeSetId}/discard": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    # ── Ontology designer checks, queries and questions ────────────────
    # Checks and queries only read, but what they read is the draft's ontology: the
    # query console is an ontology tool, so both are viewOntology, as is listing the
    # competency questions. Saving, deleting, checking and suggesting questions are manageOntology:
    # a check and a suggestion are assistant turns, as a message is.
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/checks": {"GET": ("viewOntology", "OntologyProposal")},
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/queries": {
        "POST": ("viewOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/questions/{questionId}/check": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/studio/question-suggestions": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/studio/questions": {"GET": ("viewOntology", "Ontology")},
    "/namespaces/{namespaceId}/studio/questions/{questionId}": {
        "PUT": ("manageOntology", "Ontology"),
        "DELETE": ("manageOntology", "Ontology"),
    },
    # ── Rules (SHACL governance: value and cross-field rules) ────────────────────────────
    # Rules are ontology-governance artifacts (the SHACL analog of the
    # proposals above). READS → viewOntology: a rule definition (shape IRIs,
    # property paths, SPARQL/Turtle rule bodies, datatype/enum/pattern
    # constraints) is ontology SCHEMA, not query results, so a schema-blind
    # role (data-analyst, which lacks viewOntology at the schema
    # -visibility boundary) must not read them — otherwise it could recover the
    # very shape/class/property identifiers that response-level scrubbing
    # (scrub_trace_step) withholds. WRITES / job launches →
    # manageOntology (data-steward, namespace-owner, namespace-maintainer,
    # platform-admin — the roles that may change the governed ontology).
    # Resource type Ontology, namespace-scoped. Without these entries all 15
    # /rules operations (12 paths) fell through to denyAll.
    "/namespaces/{namespaceId}/rules": {
        "GET": ("viewOntology", "Ontology"),
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/{ruleId}": {
        "GET": ("viewOntology", "Ontology"),
        "PUT": ("manageOntology", "Ontology"),
        "DELETE": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/{ruleId}/turtle": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/draft": {
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/publish": {
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/infer": {
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/infer/jobs/{jobId}": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/import/upload-url": {
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/import": {
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/import/jobs/{jobId}": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/dry-run": {
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/rules/dry-run/jobs/{jobId}": {
        "GET": ("viewOntology", "Ontology"),
    },
    # ── Data Layer (Serve) — runtime query/retrieval ─────────────────────
    "/namespaces/{namespaceId}/query": {
        "POST": ("query", "Namespace"),
    },
    "/namespaces/{namespaceId}/translate": {
        "POST": ("translateQuery", "Namespace"),
    },
    # RunSparqlQuery (the Ontology designer's query console over the deployed ontology): the
    # caller writes SPARQL in the ontology's classes and properties, so like the draft console
    # (POST .../studio/queries) it is an ontology tool, gated on viewOntology rather than query
    # (a schema-blind role is denied it). Serve's own checks still apply: it admits the
    # namespace on query, its firewall applies the caller's table grants to the SQL the SPARQL
    # becomes, and it withholds that SQL from a caller without viewSource.
    "/namespaces/{namespaceId}/sparql": {
        "POST": ("viewOntology", "Namespace"),
    },
    "/namespaces/{namespaceId}/kb/search": {
        "POST": ("searchDocuments", "Namespace"),
    },
    "/namespaces/{namespaceId}/graph/traverse": {
        "POST": ("traverseGraph", "Namespace"),
    },
    # DescribeSchema is a read of the namespace's ontology summary — gated
    # under ``viewOntology`` (decomposed from viewNamespace) so a schema-blind
    # role is denied it, matching MCP's ``describe_schema`` Cedar action mapping.
    "/namespaces/{namespaceId}/schema": {
        "GET": ("viewOntology", "Namespace"),
    },
    # ── Ontology graph + catalog ────────────────────────────────────────
    # Reads are gated by viewOntology (decomposed from viewNamespace, so a
    # schema-blind role is denied them); deleting an ontology is a write, gated
    # by manageOntology (same action as induce/accept). Without the DELETE entry
    # this route falls through to the ``denyAll`` default, which wrongly blocks
    # data-steward (who holds manageOntology, not an unconstrained-action role).
    "/namespaces/{namespaceId}/ontologies": {
        "GET": ("viewOntology", "Ontology"),
        "DELETE": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/ontologies/{ontologyId}": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/download": {
        "GET": ("viewOntology", "Ontology"),
    },
    # Minting a presigned PUT is a write: it hands out the ability to place an
    # artifact, so it is gated like the upload itself. Matches the sibling
    # precedents at ``/proposals/{proposalId}/upload-url`` and
    # ``/sources/upload-urls``, both of which gate the URL, not just its use.
    "/namespaces/{namespaceId}/ontologies/upload-url": {
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/upload": {
        "POST": ("manageOntology", "Ontology"),
    },
    # "fetch" reads from a remote source but writes the result into this
    # namespace's store, so it is a write despite the name.
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/fetch": {
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-from-s3": {
        "POST": ("manageOntology", "Ontology"),
    },
    # Polling a job only reveals progress, so it stays a read even though the job
    # it reports on was a write — same split as
    # ``/proposals/{proposalId}/validate/jobs/{jobId}``.
    "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-status/{jobId}": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/ontology/foundational": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/ontology/foundational/{key}/load": {
        "POST": ("manageOntology", "Ontology"),
    },
    # ── Ontology versions ──────────────────────────────────────────────
    # Listing, inspecting and polling are reads of the ontology, so they are
    # viewOntology like the other ontology reads (decomposed from viewNamespace,
    # so a schema-blind role is denied them). Deploy/rollback changes what the
    # namespace serves, so it is manageOntology like accept (data-steward and
    # above), and the ARCHIVED-namespace forbid in default.cedar applies.
    "/namespaces/{namespaceId}/ontology/versions": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/ontology/versions/{version}": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/ontology/versions/{version}/deploy": {
        "POST": ("manageOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/ontology/deployments/{deploymentId}": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/proposals/{proposalId}/repair-datatypes": {
        "POST": ("manageOntology", "OntologyProposal"),
    },
    "/namespaces/{namespaceId}/graph/ontology-overview": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/graph/search": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/graph/class": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/graph/object-property": {
        "GET": ("viewOntology", "Ontology"),
    },
    "/namespaces/{namespaceId}/graph/datatype-property": {
        "GET": ("viewOntology", "Ontology"),
    },
    # ── Platform-scoped ─────────────────────────────────────────────────
    # No {namespaceId}, so the resource id resolves to "*" (see
    # _map_request_to_cedar) and no namespace-scoped grant can ever match it.
    # ``list`` is the action that works at that scope: default.cedar permits it on
    # Namespace for every authenticated principal, the same basis
    # ``GET /namespaces`` and ``GET /roles`` already stand on. Gating this on
    # viewNamespace instead would deny every role except platform-admin, which is
    # what the unmapped default was already doing.
    "/system-health": {
        "GET": ("list", "Namespace"),
    },
}


def _map_request_to_cedar(
    http_method: str,
    resource: str,
    path_params: dict[str, str],
) -> tuple[str, str, str]:
    """Map an API Gateway request to a Cedar (action, resourceType, resourceId).

    Returns a tuple of (cedar_action, cedar_resource_type, resource_id).
    Unknown routes/methods default to ``("denyAll", "Namespace", "*")`` so a
    new endpoint that hasn't been registered here fails closed instead of
    silently inheriting read access.
    """
    route = _PATH_MAPPING.get(resource, {})
    action, resource_type = route.get(http_method, ("denyAll", "Namespace"))

    # Extract the most specific resource ID from path params
    resource_id = (
        path_params.get("namespaceId")
        or path_params.get("dataSourceId")
        or path_params.get("ontologyId")
        or path_params.get("metricId")
        or path_params.get("docSourceId")
        or "*"
    )

    return action, resource_type, resource_id


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # noqa: ARG001
    """Lambda handler for API Gateway REQUEST authorizer.

    Receives the full request context including headers, path, method,
    and path parameters — enabling Cedar action mapping from the API route.
    """
    method_arn: str = event.get("methodArn", "")
    headers: dict[str, str] = event.get("headers") or {}
    auth_token = headers.get("Authorization") or headers.get("authorization", "")
    http_method: str = (event.get("httpMethod") or "").upper()
    resource_path: str = event.get("resource", "")  # e.g. /namespaces/{id}
    path_params: dict[str, str] = event.get("pathParameters") or {}

    logger.info("Authorizer invoked", method_arn=method_arn, resource=resource_path, method=http_method)

    _check_cache_version()

    try:
        authorizer = _get_token_authorizer()
        result: TokenValidationResult = authorizer.validate(auth_token)
    except ValueError as exc:
        logger.warning("Token validation failed", error=str(exc))
        emit_authorizer_error(reason="invalid_token")
        return _build_policy("", "Deny", method_arn)
    except Exception:
        logger.exception("Unexpected error during token validation")
        emit_authorizer_error(reason="token_validation_error")
        return _build_policy("", "Deny", method_arn)

    principal_id = result.principal_id  # email
    # Blank counts as missing: the API proxy forwards no X-Coa-Principal for it, and the
    # ontology engine reads that header's absence as an internal call.
    if not principal_id or not principal_id.strip():
        logger.warning("No principal in token")
        emit_authorizer_error(reason="no_principal")
        return _build_policy("", "Deny", method_arn)

    region = os.environ["AWS_REGION"]
    rrm_table = os.environ.get("RESOURCE_ROLE_MAPPINGS_TABLE_NAME")
    roles_table = os.environ.get("ROLES_TABLE_NAME")

    global_roles: list[str] = []
    resource_roles: list[dict[str, str]] = []

    if rrm_table:
        # Role resolution runs on every gated request. Fail fast instead of
        # inheriting the DAO's background 30-second/three-attempt default.
        rrm_dao = DynamoDBDAO(rrm_table, region=region, config=sync_boto_config())
        try:
            global_roles, resource_roles = _resolve_roles(principal_id, result.groups, rrm_dao)
        except Exception:
            logger.exception("Role resolution failed, denying request")
            emit_authorizer_error(reason="role_resolution_error")
            return _build_policy(principal_id, "Deny", method_arn)

    is_allowed = False
    cedar_action, _cedar_resource_type, _cedar_resource_id = _map_request_to_cedar(
        http_method, resource_path, path_params
    )

    # 4a. Non-ACTIVE-namespace mutation guard — for mutating actions on a
    # specific namespace, fetch the namespace status and surface it to Cedar
    # as request context so the guard (forbid in default.cedar) can block
    # the mutation whenever the namespace is not ACTIVE (ARCHIVED, DELETING,
    # or DELETE_FAILED). Reads and lifecycle actions
    # (setNamespaceStatus/deleteNamespace) skip this entirely, so queries
    # remain allowed regardless of namespace status.
    cedar_context: dict[str, str] | None = None
    if cedar_action in _MUTATING_ACTIONS:
        namespace_id = path_params.get("namespaceId")
        if namespace_id:
            try:
                namespace_status = _get_namespace_status(namespace_id)
            except Exception:
                logger.exception("Namespace status lookup failed, denying request")
                emit_authorizer_error(reason="namespace_lookup_error", action=cedar_action)
                return _build_policy(principal_id, "Deny", method_arn)
            if namespace_status:
                cedar_context = {"namespaceStatus": namespace_status}

    route = (http_method, resource_path)
    policies = ""
    if roles_table:
        # Cedar evaluation runs on every gated request. Same fail-fast
        # rationale as rrm_dao above.
        roles_dao = DynamoDBDAO(roles_table, region=region, config=sync_boto_config())

        try:
            # One policy load per invocation, reused below for every
            # schema-visibility check.
            policies = _load_role_policies(global_roles, resource_roles, roles_dao)
            is_allowed = _evaluate_cedar(
                policies=policies,
                principal_id=principal_id,
                action=cedar_action,
                resource_type=_cedar_resource_type,
                resource_id=_cedar_resource_id,
                global_roles=global_roles,
                resource_roles=resource_roles,
                context=cedar_context,
            )
        except Exception:
            is_allowed = False
            logger.exception("Cedar policy evaluation failed, denying request")
            emit_authorizer_error(reason="cedar_evaluation_error", action=cedar_action)
        else:
            if not is_allowed:
                deny_reason = "deny_all_unmapped_route" if cedar_action == "denyAll" else "cedar_deny"
                emit_authorization_deny(action=cedar_action, reason=deny_reason)
    else:
        # No roles table configured — deny unless explicitly opted in to dev mode
        if os.environ.get("ALLOW_WITHOUT_ROLES", "").lower() == "true":
            logger.warning("Dev mode: allowing authenticated request without role evaluation")
            is_allowed = True
        else:
            emit_authorizer_error(reason="roles_table_not_configured", action=cedar_action)

    effect = "Allow" if is_allowed else "Deny"

    # Cedar already enforced the (action, resource) for this request, so the
    # Allow policy covers every method on the stage.
    resource_arn = method_arn
    if effect == "Allow":
        arn_prefix = method_arn.split("/", 1)[0]
        resource_arn = f"{arn_prefix}/*"

    auth_context = {
        "userId": principal_id,
        "sub": result.sub,
        "email": result.email,
        "groups": ",".join(result.groups),
        "groupsJson": json.dumps(result.groups, separators=(",", ":")),
        "globalRoles": ",".join(global_roles),
        "tokenType": result.token_type.value,
    }
    if result.agent_identity:
        auth_context["agentIdentity"] = result.agent_identity
    if is_allowed and roles_table and (_cedar_resource_type == "Metric" or route in _GRANT_LIST_ROUTES):
        # Metric definitions carry both source and ontology metadata. Grant lists carry only source metadata.
        auth_context.update(
            _schema_visibility_context(
                policies,
                principal_id,
                _cedar_resource_id,
                global_roles,
                resource_roles,
                include_ontology=route not in _GRANT_LIST_ROUTES,
            )
        )
    if is_allowed and roles_table and route in _PRINCIPAL_GRANTS_ROUTES:
        # The caller's own grant listing spans namespaces, so name the
        # namespaces where it may see source schema; overrides on grants
        # elsewhere are withheld by the handler.
        auth_context[VIEW_SOURCE_NAMESPACES] = _view_source_namespaces(
            policies, principal_id, global_roles, resource_roles
        )
    if is_allowed and not roles_table:
        # Dev mode: no Cedar, so no schema right can be proven. Grant listings
        # fail closed on a missing key; emit the withholding values explicitly.
        auth_context.update(_withheld_schema_context(route))

    logger.info(
        "Authorization decision",
        # Use the opaque OIDC sub (stable, non-PII) instead of principal_id
        # (email). Log group count, not the full membership list.
        principal_sub=result.sub,
        effect=effect,
        group_count=len(result.groups),
        global_roles=global_roles,
    )

    return _build_policy(principal_id, effect, resource_arn, auth_context)
