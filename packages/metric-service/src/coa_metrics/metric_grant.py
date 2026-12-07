# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The caller's ``allowedMetrics`` grant, as metric reads apply it.

The grant is read by the shared rule (``coa_common.metric_grant_read``, which the ontology proxy uses too): the
caller's ResourceRoleMappings items under every principal key, merged deny-wins for the request's namespace. No
grant on the namespace that declares ``allowedMetrics`` means unrestricted; otherwise the caller reads the union of
the declared lists. A metric outside it answers exactly as a metric that does not exist.

The lookup fails closed. A read without a caller identity is refused (403) and a failed grant read is a 503: no
grant information never means unrestricted.

``METRIC_GRANT_MODE=report`` is the per-deployment switch for a short report window: every read of a grant that was
read still computes the decision, logs what strict mode would hide (``metric_grant_would_hide``, as a count and
digests, never names), and serves the answer an unrestricted caller gets. It is in effect only before
``METRIC_GRANT_REPORT_UNTIL`` (``YYYY-MM-DD``, read as 00:00 UTC, or ``YYYY-MM-DDTHH:MM:SSZ``): unset, in another form
or past, the grant is strict. While it is in effect each request emits ``MetricGrantReportMode`` (and
``MetricGrantWouldHide``), with and without its ``Surface``, for an alarm.
A read without a caller identity (403) and a grant that cannot be read (503) are refused in report mode too: report
mode relaxes only the enforcement of a grant that was read. Any other value, or none, is strict.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import wraps
from typing import Any, TypeVar

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from coa_common import data_restrictions, metric_grant_read
from coa_common.config import resolve_region
from coa_common.metrics import emit_metric
from coa_common.principal_keys import authorizer_groups, build_principal_keys
from coa_common.read_deadline import check_read_deadline
from coa_common.response import api_response

from coa_metrics.api.contract import check_metric_name
from coa_metrics.neptune_client import MetricDefinition, is_storable_metric_name

logger = structlog.get_logger(__name__)

REPORT_MODE = "report"
METRICS_NAMESPACE = "COA/MetricService"
_REPORT_MODE_WARNED: set[str] = set()
_REQUEST_GRANT = "_coa_resolved_metric_grant"
Handler = Callable[[dict[str, Any], Any], dict[str, Any]]
Admission = Callable[[dict[str, Any], "MetricGrant"], None]


def report_mode_in_effect() -> bool:
    """Whether ``METRIC_GRANT_MODE=report`` holds now: only before ``METRIC_GRANT_REPORT_UNTIL``.

    Fails closed: an unset, unreadable or past end time means strict, with one warning per cold start saying why.
    """
    if os.environ.get("METRIC_GRANT_MODE", "") != REPORT_MODE:
        return False
    raw = os.environ.get("METRIC_GRANT_REPORT_UNTIL", "")
    until = _report_until(raw)
    if until is None:
        _warn_once("metric_grant_report_mode_misconfigured", until=raw)
        return False
    if datetime.now(UTC) >= until:
        _warn_once("metric_grant_report_mode_expired", until=until.isoformat())
        return False
    return True


def _report_until(raw: str) -> datetime | None:
    """The end time: exactly ``YYYY-MM-DD`` (00:00 UTC) or ``YYYY-MM-DDTHH:MM:SSZ``, as synth accepts it; else None."""
    for form in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            parsed = datetime.strptime(raw, form)
        except ValueError:
            continue
        if parsed.strftime(form) == raw:  # strptime alone also takes unpadded fields
            return parsed.replace(tzinfo=UTC)
    return None


def _warn_once(event: str, **fields: Any) -> None:
    if event not in _REPORT_MODE_WARNED:
        _REPORT_MODE_WARNED.add(event)
        logger.warning(event, **fields)


def _digest(namespace: str, name: str) -> str:
    """A name an operator can match but a log does not show: SHA-256 of ``namespace/name``, 12 hex characters."""
    return hashlib.sha256(f"{namespace}/{name}".encode()).hexdigest()[:12]


_M = TypeVar("_M", bound=MetricDefinition)


class GrantRefusedError(Exception):
    """The caller's grant cannot be established; ``response`` is the answer for every metric name alike."""

    def __init__(self, reason: str, response: dict[str, Any]) -> None:
        """``reason`` names the case in logs; ``response`` is the API answer."""
        super().__init__(reason)
        self.reason = reason
        self.response = response


@dataclass(frozen=True)
class MetricGrant:
    """Which metrics of one namespace the caller may read, on one surface."""

    surface: str
    namespace: str
    allowed: frozenset[str] | None
    strict: bool
    data_profile: dict[str, Any] | None = None
    """The caller's table and column restrictions (``data_profile``), read only for ``DATA_SURFACES``."""
    name_aliases: frozenset[str] = frozenset()
    """Current names resolved from metric ids; these do not authorize same-named segments."""
    target_names: Mapping[str, str] = field(default_factory=dict)
    """Current names of authorized object identities (``kind:id``), for target-local write admission."""

    @property
    def readable_names(self) -> list[str] | None:
        """The names to scope a store read to under strict mode, sorted; None when the read is not scoped.

        A name that cannot name a stored metric is dropped here, so it never reaches a query.
        """
        if not self.strict or self.allowed is None:
            return None
        return sorted(n for n in self.allowed if check_metric_name(n) is None and is_storable_metric_name(n))

    def permits(self, name: str) -> bool:
        """Whether the answer may include ``name``; in report mode always, with what strict would hide logged."""
        return not self.hidden([name])

    def _declared_only(self) -> MetricGrant:
        """The grant without metric-name aliases, for segment and explicit-key admission."""
        return self if self.allowed is None else replace(self, allowed=self.allowed - self.name_aliases)

    def permits_object(self, name: str, object_id: str, *, kind: str = "metric") -> bool:
        """Whether a governed object (a segment or a metric) is readable: the grant names it by name or by id."""
        if self.allowed is None or object_id in self.allowed:
            return True
        if kind == "segment":
            return self._declared_only().permits(name)
        return self.permits(name)

    def require_write(self, name: str, object_id: str = "", *, kind: str = "metric") -> None:
        """Require authority before looking up a write target or a name conflict.

        A new name must be granted before creation. An explicit id authorizes a target identified only by that id;
        it cannot authorize taking an unrelated, ungranted name. Existing id grants are resolved to their current
        names at the shared caller entry point.
        """
        if self.allowed is None:
            return
        declared_grant = self._declared_only()
        declared = declared_grant.allowed or frozenset()
        target_grant = declared_grant if kind == "segment" else self
        name_allowed = not name or target_grant.permits(name)
        if object_id in declared and self.target_names.get(f"{kind}:{object_id}") == name:
            name_allowed = True
        key_allowed = not object_id or declared_grant.permits(object_id)
        if not (name_allowed and key_allowed):
            raise GrantRefusedError("write_not_permitted", api_response(403, {"message": "Access denied"}))

    def screen(self, metrics: Sequence[_M]) -> list[_M]:
        """The metrics the caller may read, in order; in report mode all of them."""
        hidden = set(self.hidden(m.name for m in metrics))
        return [m for m in metrics if m.name not in hidden]

    def hidden(self, names: Iterable[str]) -> list[str]:
        """The names strict mode hides; in report mode they are logged and none is hidden."""
        if self.allowed is None:
            return []
        denied = [n for n in names if n not in self.allowed]
        if denied and not self.strict:
            digests = sorted(_digest(self.namespace, n) for n in denied)
            logger.warning(
                "metric_grant_would_hide",
                surface=self.surface,
                namespace=self.namespace,
                hidden_count=len(denied),
                hidden_digests=digests,
            )
            emit_metric(
                METRICS_NAMESPACE, "MetricGrantWouldHide", len(denied), unit="Count", rollup=True, Surface=self.surface
            )
            return []
        return denied

    def to_record(self) -> dict[str, Any]:
        """Admission metadata retained for diagnostics; workers re-read the trusted owner's current grant."""
        return {"allowedMetrics": None if self.allowed is None else sorted(self.allowed), "strict": self.strict}


def overwrite_conflict(name: str, namespace: str) -> str:
    """Why an import does not overwrite a stored metric the grant denies: its existence only, as a create's 409."""
    return f"a metric named '{name}' already exists in namespace '{namespace}'; it was not overwritten"


def from_record(record: Any, namespace: str, surface: str) -> MetricGrant:
    """The grant an import job recorded; a missing or malformed record permits no stored metric (fail closed)."""
    allowed = record.get("allowedMetrics") if isinstance(record, dict) else ()
    strict = record.get("strict") if isinstance(record, dict) else True
    if allowed is not None and not (isinstance(allowed, list) and all(isinstance(n, str) for n in allowed)):
        allowed = ()
    if not isinstance(strict, bool):
        allowed, strict = (), True
    strict = strict or not report_mode_in_effect()  # admitted under report mode: strict once it has ended
    return MetricGrant(
        surface=surface, namespace=namespace, allowed=None if allowed is None else frozenset(allowed), strict=strict
    )


def _owner_can_import(owner: dict[str, Any], items: list[dict[str, Any]], namespace: str) -> bool:
    """Evaluate the same manageMetric action and principal keys as the REST authorizer.

    Metric restrictions also use sub aliases. Those aliases cannot supply extra Cedar roles for a route
    whose authenticated principal is userId (the email for the REST authorizer).
    """
    # Only the import worker evaluates Cedar policies. Keep it off the CRUD cold-start path.
    from coa_authorization import policy_evaluator, policy_loader

    principal = owner.get("userId") or owner.get("email") or owner["sub"]
    keys = build_principal_keys(user_id=principal, email="", groups=authorizer_groups(owner))
    roles = [
        (i["role"], i["resourceId"])
        for i in items
        if i.get("principalKey") in keys and i.get("role") and i.get("resourceId")
    ]
    global_roles = [role for role, resource in roles if resource == "GLOBAL"]
    resource_roles = [{"role": role, "resourceUID": resource} for role, resource in roles if resource != "GLOBAL"]
    try:
        policies = policy_loader.load_policies_for_roles(
            {"default", *(role for role, _ in roles)}, os.environ["ROLES_TABLE_NAME"], resolve_region()
        )
    except (BotoCoreError, ClientError, KeyError):
        raise _unreadable() from None
    return policy_evaluator.evaluate(
        policies,
        principal,
        "manageMetric",
        "Metric",
        namespace,
        global_roles,
        resource_roles,
        resource_attrs={"namespace": namespace},
        context={"namespaceStatus": "ACTIVE"},
    ).allowed


def for_job(job: dict[str, Any], namespace: str, surface: str, *, entry_name: str | None = None) -> MetricGrant:
    """The job owner's current grant; an unowned job or vanished authority permits no mutation.

    ``grantCaller`` is recorded only from trusted authorizer context at admission. Old jobs without an established
    owner are refused, including restored plans. A current backend read failure remains retryable (503).
    """
    deny_all = from_record({"allowedMetrics": [], "strict": True}, namespace, surface)
    owner = job.get("grantCaller")
    if not isinstance(owner, dict) or not any(owner.get(k) for k in ("sub", "userId", "email")):
        logger.warning("metric_grant_job_owner_unavailable", surface=surface, namespace=namespace)
        return deny_all
    try:
        items = metric_grant_read.caller_grants(owner, namespace)
    except metric_grant_read.NoCallerIdentityError:
        logger.warning(
            "metric_grant_job_authority_unavailable", surface=surface, namespace=namespace, reason="no_caller_identity"
        )
        return deny_all
    except metric_grant_read.GrantReadError:
        raise _unreadable() from None
    if not any(item.get("resourceId") in {namespace, "GLOBAL"} and item.get("role") for item in items):
        logger.warning(
            "metric_grant_job_authority_unavailable", surface=surface, namespace=namespace, reason="no_namespace_role"
        )
        return deny_all
    if not _owner_can_import(owner, items, namespace):
        logger.warning(
            "metric_grant_job_authority_unavailable",
            surface=surface,
            namespace=namespace,
            reason="manage_metric_denied",
        )
        return deny_all
    strict = not report_mode_in_effect()
    if not strict:
        emit_metric(METRICS_NAMESPACE, "MetricGrantReportMode", 1, unit="Count", rollup=True, Surface=surface)
    return _resolved_grant(
        metric_grant_read.metrics_of(items, namespace), namespace, surface, strict, entry_name=entry_name
    )


def for_caller(event: dict[str, Any], namespace: str, surface: str) -> MetricGrant:
    """The grant of the caller of ``event`` on ``namespace``.

    Raises:
        GrantRefusedError: no caller identity (403), or a grant that could not be read or that the merge cannot read
            (503 "retry later"), in every mode. Report mode relaxes only the enforcement of a grant that was read.
    """
    resolved = event.get(_REQUEST_GRANT)
    # This object is installed only by guarded() in this process. A JSON event's dictionary cannot supply it.
    if isinstance(resolved, MetricGrant) and resolved.namespace == namespace and resolved.surface == surface:
        return resolved
    strict = not report_mode_in_effect()
    if not strict:
        emit_metric(METRICS_NAMESPACE, "MetricGrantReportMode", 1, unit="Count", rollup=True, Surface=surface)
    check_read_deadline()
    declared = _allowed_metrics(event, namespace)
    check_read_deadline()
    profile = data_profile(event, namespace) if surface in DATA_SURFACES else None
    check_read_deadline()
    return _resolved_grant(declared, namespace, surface, strict, profile)


def _resolved_grant(
    declared: frozenset[str] | None,
    namespace: str,
    surface: str,
    strict: bool,
    profile: dict[str, Any] | None = None,
    *,
    entry_name: str | None = None,
) -> MetricGrant:
    targets: dict[str, str] = {}
    allowed = _current_names(declared, namespace, targets, entry_name)
    return MetricGrant(
        surface=surface,
        namespace=namespace,
        allowed=allowed,
        strict=strict,
        data_profile=profile,
        name_aliases=allowed - declared if allowed is not None and declared is not None else frozenset(),
        target_names=targets,
    )


def _current_names(
    allowed: frozenset[str] | None,
    namespace: str,
    targets: dict[str, str],
    entry_name: str | None,
) -> frozenset[str] | None:
    """Add the current names of authorized ids, so name routes apply the same grant as model routes.

    Resolving an existing id never grants a new name supplied by a writer. Reads stay namespace scoped, and failure
    to establish the correspondence fails closed instead of treating the id as unrestricted authority.
    """
    if not allowed:
        return allowed
    from coa_metrics import metric_grant_names, neptune_client

    prefix = neptune_client._metric_uri(namespace, "")
    prefixes = (prefix, f"{namespace}:")
    stripped = [(value, value.removeprefix(p)) for value in allowed for p in prefixes if value.startswith(p)]
    aliases = {name for _, name in stripped}
    targets.update({f"metric:{value}": name for value, name in stripped})

    identifiers = metric_grant_names.key_candidates(allowed)
    if identifiers:
        try:
            found = metric_grant_names.current_targets(namespace, identifiers)
            targets.update(found)
            aliases.update(name for identity, name in found.items() if identity.startswith("metric:"))
            # Only server-shaped ids can identify a legacy raw metric projection.
            unresolved = {
                key
                for key in identifiers
                if len(key) == 26
                and key.isascii()
                and key.isalnum()
                and not any(f"{kind}:{key}" in found for kind in ("metric", "segment"))
            }
            for key, name in _legacy_targets(namespace, unresolved, entry_name):
                aliases.add(name)
                targets[f"metric:{key}"] = name
        except Exception:
            logger.warning("metric_grant_id_resolution_failed", namespace=namespace)
            emit_metric(METRICS_NAMESPACE, "MetricGrantReadFailed", 1, unit="Count")
            raise _unreadable() from None
    return allowed | frozenset(
        name for name in aliases if check_metric_name(name) is None and is_storable_metric_name(name)
    )


def _legacy_targets(namespace: str, unresolved: set[str], entry_name: str | None) -> Iterable[tuple[str, str]]:
    from coa_metrics import governed_store, neptune_client

    if not unresolved:
        return
    neptune = neptune_client.MetricNeptuneClient()
    if entry_name is not None:
        key = governed_store.metric_store_id(namespace, entry_name)
        if key in unresolved and neptune.list_metric_names(namespace, limit=1, name=entry_name):
            yield key, entry_name
        return
    offset = 0
    while unresolved:
        names = neptune.list_metric_names(namespace, limit=1000, offset=offset)
        for name in names:
            key = governed_store.metric_store_id(namespace, name)
            if key in unresolved:
                yield key, name
                unresolved.remove(key)
        if len(names) < 1000:
            return
        offset += len(names)


def request_body(event: dict[str, Any]) -> dict[str, Any]:
    """Read a request's JSON structure for admission, including API Gateway base64 bodies.

    Shape failures are left to the handler's existing validation; no malformed structure can name a write target.
    """
    raw = event.get("body") or ""
    try:
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw, validate=True).decode("utf-8")
        body = json.loads(raw)
    except (ValueError, TypeError, RecursionError, binascii.Error, UnicodeError):
        return {}
    return body if isinstance(body, dict) else {}


def replay_context(event: dict[str, Any]) -> list[str] | None:
    """Bind a restricted caller's cached answers to the authority established before replay.

    A token created under wider authority cannot replay stored diagnostics after a strictly enforced grant changes.
    Unrestricted callers and callers in report mode keep the existing fingerprint (None), including records from the
    previous release.
    """
    grant = event.get(_REQUEST_GRANT)
    if not isinstance(grant, MetricGrant):
        raise _unreadable()
    return sorted(grant.allowed) if grant.strict and grant.allowed is not None else None


def guarded(surface: str, *, admit: Admission | None = None) -> Callable[[Handler], Handler]:
    """Establish current authority before a handler or its idempotent response replay.

    Put this outside the idempotent decorator. The handler reuses the resolved grant, so a successful request reads
    it once; a caller cannot inject the cached object through a JSON API or Lambda event.
    """

    def decorate(handler: Handler) -> Handler:
        @wraps(handler)
        def call(event: dict[str, Any], context: Any) -> dict[str, Any]:
            path = event.get("pathParameters") or {}
            namespace = path.get("namespaceId", "")
            try:
                grant = for_caller(event, namespace, surface)
                name = None
                if surface == "UpdateMetric":
                    name = path.get("name")
                elif surface in {"CreateMetric", "ValidateMetric"}:
                    name = request_body(event).get("name")
                if isinstance(name, str) and name:
                    grant.require_write(name)
                if admit is not None:
                    admit(event, grant)
            except GrantRefusedError as refused:
                return refused.response
            return handler({**event, _REQUEST_GRANT: grant}, context)

        return call

    return decorate


DATA_SURFACES = frozenset(
    {
        "EvaluateMetrics",
        "CompileMetrics",
        "GetEvaluateCatalog",
        "ListSegments",
        "GetSegment",
        "ValidateMetric",
        "GetMetric",
        "GetImportJob",
        "ListMetrics",
        "ExportOsi",
        "ExportMetrics",
    }
)
"""The surfaces that read the caller's table and column grant: the one that runs SQL on its behalf, the one that shows
the SQL it would run, those that list or export definitions over its tables, and the one that reports what its source
catalog holds."""


def _authorizer(event: dict[str, Any]) -> dict[str, Any]:
    return (event.get("requestContext") or {}).get("authorizer") or {}


def _no_identity() -> GrantRefusedError:
    return GrantRefusedError("no_identity", api_response(403, {"message": "Access denied"}))


def _unreadable() -> GrantRefusedError:
    return GrantRefusedError(
        "grant_read_failed", api_response(503, {"message": "the metric catalog is unavailable; retry later"})
    )


def unresolved_read(event: dict[str, Any]) -> GrantRefusedError:
    """Fail closed when the grant deadline expires before the dependency answered."""
    try:
        keys = metric_grant_read.principal_keys(_authorizer(event))
    except metric_grant_read.NoCallerIdentityError:
        return _no_identity()
    return _unreadable() if keys else _no_identity()


def _allowed_metrics(event: dict[str, Any], namespace: str) -> frozenset[str] | None:
    try:
        return metric_grant_read.allowed_metrics(_authorizer(event), namespace)
    except metric_grant_read.NoCallerIdentityError:
        raise _no_identity() from None
    except metric_grant_read.GrantReadError:
        raise _unreadable() from None


def data_profile(event: dict[str, Any], namespace: str) -> dict[str, Any] | None:
    """The caller's ``tableAllowlist`` and ``columnDenylist`` on ``namespace``, as ``SQLFirewall.evaluate`` reads them.

    None when no grant restricts tables or columns. Report mode never relaxes it.

    Raises:
        GrantRefusedError: no caller identity (403), or a grant that could not be read or holds a restriction the
            shared merge cannot read (503 "retry later"), as for the metric grant.
    """
    try:
        items = metric_grant_read.caller_grants(_authorizer(event), namespace)
        data_restrictions.require_readable(items, namespace)
    except metric_grant_read.NoCallerIdentityError:
        raise _no_identity() from None
    except metric_grant_read.GrantReadError:
        raise _unreadable() from None
    except data_restrictions.UnreadableGrantError:
        logger.warning("metric_grant_data_restrictions_unreadable", namespace=namespace)
        raise _unreadable() from None
    restrictions = data_restrictions.namespace_restrictions(items, namespace)
    if restrictions is None:
        return None
    profile: dict[str, Any] = {}
    if restrictions.table_allowlist is not None:
        profile["tableAllowlist"] = restrictions.table_allowlist
    if restrictions.column_denylist:
        profile["columnDenylist"] = restrictions.column_denylist
    return profile or None
