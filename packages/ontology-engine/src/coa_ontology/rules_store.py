# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Namespace-level Rules store (Governance → Rules).

A **standalone** store for SHACL constraint/rule "Rules", independent of the
proposal flow..

Persistence: a single JSON document per namespace in S3, holding a flat list of
Rule records::

    s3://{ontology-bucket}/ontologies/{namespace}/rules/config.json

A Rule is the standalone, reviewable unit the UI edits. For SHACL *publication*
the flat list is projected into the existing ``ConstraintConfig`` model and fed
to the unchanged compilers (``compile_to_shacl`` / ``compile_rules_to_shacl``),
which write ``constraints_shacl.ttl`` / ``rules_shacl.ttl`` into ``latest/`` —
the exact artifacts the serve-side runtime validator already consumes. This
decouples SHACL publication from proposal *accept* while reusing the model, the
compilers, and the serve contract verbatim.

Rule kinds map onto the constraint model:
  - kind=value       -> a PropertyConstraint under ClassConstraints(class_uri)
  - kind=cross_field -> a PropertyConstraint of a rule type (temporal/cross_field/
                        custom), OR raw ``turtle`` merged via custom_rules_turtle.

Only ACTIVE rules publish. INFERRED/IMPORTED land as PENDING_REVIEW and must be
reviewed (enabled -> ACTIVE) by a human before they appear in the artifacts.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES
from coa_common.shacl.rule_identity import annotate_rule_shapes, clean_rule_name
from coa_common.shacl.safety import UnsafeShapesError, blank_node_safe_merge, check_pattern, screen_shapes_turtle

# The property-shape constraints serve evaluates on query results (one shared set, so
# publish and serve cannot disagree on what is enforced).
from coa_common.shacl.shape_source import _PROPERTY_CONSTRAINT_PREDICATES as _SERVE_CHECKED_PREDICATES
from coa_common.shacl.shape_source import _ROW_UNCHECKABLE, has_rule_constructs, value_rule_checks_anything
from pyshacl import validate as shacl_validate
from rdflib import OWL, RDF, RDFS, Graph, Literal, Namespace, URIRef
from rdflib.collection import Collection

from coa_ontology import dynamo_store

_log = structlog.get_logger(__name__)

# S3 layout --------------------------------------------------------------
# Mirrors proposals._S3_PREFIX ("ontologies"): the induced-ontology artifact
# root, under which each namespace's latest/ SHACL artifacts also live. Kept as a
# local constant because proposals.py owns the publish-side copy and dynamo_store
# does not export it.
_S3_PREFIX = "ontologies"
_RULES_ARTIFACT = "rules/config.json"

# The canonical "0 active rules" rules artifact. Valid Turtle carrying only
# the SHACL prefix and no sh:rule / sh:sparql, so ShapeSource.load parses it to
# the empty-shapes result and fires nothing. Published (overwriting any stale
# non-empty artifact) whenever a namespace compiles to zero rules — making a
# full rule-disable / un-publish authoritative on S3 rather than leaving the
# previous rules in place.
_EMPTY_RULES_ARTIFACT = "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"


def _rules_key(namespace: str) -> str:
    return f"{_S3_PREFIX}/{namespace}/{_RULES_ARTIFACT}"


# Domain constants (mirror the Smithy enums) -----------------------------
KIND_VALUE = "value"
KIND_CROSS_FIELD = "cross_field"

SOURCE_DB = "db_constraint"
SOURCE_INFERRED = "llm_inferred"
SOURCE_USER = "user_added"
SOURCE_IMPORTED = "imported"

STATUS_PENDING = "pending_review"
STATUS_ACTIVE = "active"
STATUS_DISABLED = "disabled"

# Sources that must be human-reviewed before they publish.
_PENDING_SOURCES = {SOURCE_INFERRED, SOURCE_IMPORTED}

# The ConstraintConfig/PropertyConstraint model (validation.shapes.config)
# predates the Rules store and its ``ConstraintSource`` enum has no IMPORTED
# member — it only knows db_constraint / llm_inferred / user_added. Projecting
# an IMPORTED-source rule straight through therefore fails PropertyConstraint
# validation and the rule is silently dropped at publish. Rather than widen the
# shared enum (owned elsewhere), map a Rule's store-side source onto the nearest
# valid ConstraintSource for the projection. IMPORTED -> USER_ADDED: an imported
# rule is human-curated governance intent, same provenance tier as user_added.
_SOURCE_TO_CONSTRAINT_SOURCE = {
    SOURCE_DB: SOURCE_DB,
    SOURCE_INFERRED: SOURCE_INFERRED,
    SOURCE_USER: SOURCE_USER,
    SOURCE_IMPORTED: SOURCE_USER,
}

# Sentinels for update_rule's tri-state ``spec`` field: distinguishes "field
# omitted → leave unchanged" (_UNCHANGED) from "explicit request to drop the
# stored spec" (_CLEAR). A plain None can't carry that distinction because the
# router reads missing keys as None.
_UNCHANGED = object()
_CLEAR = object()


class RuleValidationError(ValueError):
    """A Rule failed validation (bad kind/source/status/spec)."""


class RuleUnderSpecifiedError(RuleValidationError):
    """A Rule has no runnable definition yet (e.g. a description-only import)."""


class RuleNotFoundError(KeyError):
    """No Rule with the given id exists in the namespace."""


class RuleConflictError(ValueError):
    """A Rule with the same name already exists in the namespace."""


# The 409 detail for an edit made from an out-of-date copy of a rule.
STALE_RULE_MESSAGE = "This rule was changed by someone else since you opened it. Reload it to see the latest version."


class RuleStaleError(RuleConflictError):
    """The caller edited a copy of the rule older than the stored one."""

    def __init__(self) -> None:
        """Carry the user-facing 409 message."""
        super().__init__(STALE_RULE_MESSAGE)


class RuleConcurrencyError(RuntimeError):
    """Could not commit a Rules read-modify-write after the CAS retry budget.

    Raised when config.json kept changing under us (sustained concurrent writers)
    for _RMW_MAX_ATTEMPTS. The API layer maps this to a 409 so the client can
    retry, rather than letting a stale snapshot silently clobber another writer.
    """


@dataclass
class Rule:
    """One standalone, reviewable SHACL Rule."""

    rule_id: str
    name: str
    kind: str
    source: str
    status: str
    class_uri: str | None = None
    property: str | None = None
    description: str = ""
    spec: dict[str, Any] = field(default_factory=dict)
    turtle: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def to_wire(self) -> dict[str, Any]:
        """Serialize to the Smithy ``Rule`` wire shape (camelCase)."""
        out: dict[str, Any] = {
            "ruleId": self.rule_id,
            "name": self.name,
            "kind": self.kind,
            "source": self.source,
            "status": self.status,
            "description": self.description,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }
        if self.class_uri:
            out["classUri"] = self.class_uri
        if self.property:
            out["property"] = self.property
        if self.spec:
            out["spec"] = self.spec
        if self.turtle:
            out["turtle"] = self.turtle
        return out

    def to_json(self) -> dict[str, Any]:
        """Serialize to the stored JSON shape (snake_case, lossless)."""
        return {
            "rule_id": self.rule_id,
            "name": self.name,
            "kind": self.kind,
            "source": self.source,
            "status": self.status,
            "class_uri": self.class_uri,
            "property": self.property,
            "description": self.description,
            "spec": self.spec,
            "turtle": self.turtle,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Rule:
        """Build a Rule from its stored JSON shape."""
        return cls(
            rule_id=d["rule_id"],
            name=d["name"],
            kind=d["kind"],
            source=d["source"],
            status=d["status"],
            class_uri=d.get("class_uri"),
            property=d.get("property"),
            description=d.get("description", ""),
            spec=d.get("spec") or {},
            turtle=d.get("turtle"),
            created_at=d.get("created_at", ""),
            updated_at=d.get("updated_at", ""),
        )


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _validate(kind: str, source: str, status: str) -> None:
    if kind not in (KIND_VALUE, KIND_CROSS_FIELD):
        raise RuleValidationError(f"invalid kind: {kind!r}")
    if source not in (SOURCE_DB, SOURCE_INFERRED, SOURCE_USER, SOURCE_IMPORTED):
        raise RuleValidationError(f"invalid source: {source!r}")
    if status not in (STATUS_PENDING, STATUS_ACTIVE, STATUS_DISABLED):
        raise RuleValidationError(f"invalid status: {status!r}")


# ── Raw store I/O ───────────────────────────────────────────────────────


def _load(namespace: str) -> list[Rule]:
    """Load all Rules for a namespace (empty list if the store is absent)."""
    raw = dynamo_store._get_s3_text(_rules_key(namespace))
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        _log.error("rules store: corrupt JSON for %s: %s", namespace, e)
        raise RuleValidationError(f"corrupt rules store for {namespace}") from e
    return [Rule.from_json(c) for c in data.get("rules", [])]


_MISSING_OBJECT_CODES = frozenset({"NoSuchKey", "NoSuchBucket", "404", "NotFound"})


def _head_object(key: str) -> dict[str, Any] | None:
    """Return the S3 head of ``key``, or None when the object is absent.

    Only an S3 "not found" answer means absent. Any other failure, including one
    with no S3 response at all (a timeout or connection error), is re-raised.
    """
    try:
        return dynamo_store._get_s3().head_object(Bucket=dynamo_store._S3_BUCKET, Key=key)
    except Exception as e:  # noqa: BLE001 — classified below, re-raised unless "not found"
        resp = getattr(e, "response", None)
        if not isinstance(resp, dict):
            raise
        if str(resp.get("Error", {}).get("Code") or "") in _MISSING_OBJECT_CODES:
            return None
        raise


def _current_etag(key: str) -> str | None:
    """Return the current ETag of ``key``, or None when the object is absent."""
    head = _head_object(key)
    return head.get("ETag") if head else None


def _current_rules_etag(namespace: str) -> str | None:
    """The ETag of the namespace's rules object, or None if absent (first write)."""
    return _current_etag(_rules_key(namespace))


# S3 rejects a conditional write two ways: 412 PreconditionFailed when the object
# changed since we read it, and 409 ConditionalRequestConflict when another
# conditional write to the same key is in flight. Both mean "re-read and retry".
_CAS_CONFLICT_CODES = frozenset({"PreconditionFailed", "ConditionalRequestConflict"})


def _is_precondition_failed(exc: Exception) -> bool:
    """True when ``exc`` is an S3 conditional-write conflict (412 or 409)."""
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        code = str(resp.get("Error", {}).get("Code") or "")
        status = resp.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return code in _CAS_CONFLICT_CODES or status in (409, 412)
    return False


# Max compare-and-swap attempts for a read-modify-write against config.json. Each
# retry re-reads the current state and re-applies the mutation, so N bounds a
# livelock under heavy concurrent editing while still absorbing the normal 1-2
# collisions. Exceeding it surfaces a 409-worthy CheckConcurrencyError.
_RMW_MAX_ATTEMPTS = 5


def _mutate_and_save[T](namespace: str, mutate: Callable[[list[Rule]], T]) -> T:
    """Read-modify-write the namespace's Rules with a compare-and-swap retry.

    ``mutate`` receives the freshly-loaded rule list, mutates it in place (and/or
    returns a value), and the result is published with a conditional put. On a 412
    (a concurrent writer committed between our read and write) we RE-LOAD the now-
    current state and RE-APPLY ``mutate`` against it, rather than re-PUTting our
    stale snapshot — that is what actually prevents the lost-update the plain
    conditional-put in :func:`_save` only half-closed (it re-issued the same body,
    silently clobbering the concurrent writer's fields).

    ``mutate`` MUST be idempotent w.r.t. re-execution on fresh state: it is called
    again from scratch on each retry, so it must re-derive its decisions (name
    conflicts, fingerprints, membership) from the list it is handed — which also
    means a conflict introduced by the concurrent writer is correctly detected on
    the retry instead of being overwritten. It must not carry state across calls.

    Returns whatever the final successful ``mutate`` invocation returns.
    """
    last_exc: Exception | None = None
    for _attempt in range(_RMW_MAX_ATTEMPTS):
        etag = _current_rules_etag(namespace)
        rules = _load(namespace)
        before = json.dumps([c.to_json() for c in rules], sort_keys=True)
        result = mutate(rules)
        after = json.dumps([c.to_json() for c in rules], sort_keys=True)
        # No-op mutation (e.g. an import where everything was skipped as
        # unchanged): skip the write entirely so we don't burn a conditional PUT
        # or manufacture a 412 against a concurrent writer for zero net change.
        if before == after:
            return result
        body = json.dumps({"version": 1, "rules": [c.to_json() for c in rules]}, indent=2).encode("utf-8")
        try:
            _put_rules_body(namespace, body, etag)
            return result
        except Exception as e:  # noqa: BLE001 — retry only on a CAS conflict, re-raise otherwise
            if not _is_precondition_failed(e):
                raise
            last_exc = e
            # Short randomized backoff so contending writers stop colliding.
            time.sleep(random.uniform(0.05, 0.2) * (_attempt + 1))
            _log.info(
                "rules config.json CAS collision for %s (attempt %d/%d); re-reading and re-applying",
                namespace,
                _attempt + 1,
                _RMW_MAX_ATTEMPTS,
            )
    # Exhausted retries under sustained contention — surface it rather than risk a
    # silent lost update. Callers may map this to a 409.
    raise RuleConcurrencyError(
        f"could not commit Rules for namespace {namespace!r} after "
        f"{_RMW_MAX_ATTEMPTS} attempts due to concurrent writers"
    ) from last_exc


def _put_rules_body(namespace: str, encoded: bytes, etag: str | None) -> None:
    """Conditional PutObject of a pre-serialized rules body (shared by CAS)."""
    _put_json_conditional(_rules_key(namespace), encoded, etag)


def _put_json_conditional(key: str, encoded: bytes, etag: str | None) -> None:
    """Conditional PutObject of a JSON body: only if ``key`` still has ``etag`` (or is still absent)."""
    kwargs: dict[str, Any] = {
        "Bucket": dynamo_store._S3_BUCKET,
        "Key": key,
        "Body": encoded,
        "ContentType": "application/json",
    }
    if etag:
        kwargs["IfMatch"] = etag
    else:
        kwargs["IfNoneMatch"] = "*"
    dynamo_store._get_s3().put_object(**kwargs)


# ── CRUD ────────────────────────────────────────────────────────────────


def list_rules(namespace: str, *, kind: str | None = None, status: str | None = None) -> list[Rule]:
    """List Rules, optionally filtered by kind and/or status."""
    rules = _load(namespace)
    if kind:
        rules = [c for c in rules if c.kind == kind]
    if status:
        rules = [c for c in rules if c.status == status]
    return rules


def get_rule(namespace: str, rule_id: str) -> Rule:
    """Fetch a single Rule by id, or raise RuleNotFoundError."""
    for c in _load(namespace):
        if c.rule_id == rule_id:
            return c
    raise RuleNotFoundError(rule_id)


def _same_name(a: str, b: str) -> bool:
    """Whether two rule names read the same in the trace, which shows the cleaned name."""
    return clean_rule_name(a) == clean_rule_name(b)


def create_rule(
    namespace: str,
    *,
    name: str,
    kind: str,
    source: str = SOURCE_USER,
    class_uri: str | None = None,
    property: str | None = None,
    description: str = "",
    spec: dict[str, Any] | None = None,
    turtle: str | None = None,
    status: str | None = None,
) -> Rule:
    """Create a Rule. USER_ADDED defaults ACTIVE; inferred/imported -> pending.

    ``status`` may ask for DISABLED instead. A rule whose source needs review
    (inferred / imported) can never be created ACTIVE, and pending review is only
    for those sources.
    """
    default = STATUS_PENDING if source in _PENDING_SOURCES else STATUS_ACTIVE
    if status is None:
        status = default
    elif status == STATUS_ACTIVE and source in _PENDING_SOURCES:
        raise RuleValidationError(f"a {source} rule needs review; it cannot be created active")
    elif status == STATUS_PENDING and source not in _PENDING_SOURCES:
        raise RuleValidationError("review is for inferred and imported rules; create this rule active or disabled")
    _validate(kind, source, status)
    validate_rule_content(turtle, spec)
    validate_spec_compiles(spec, turtle, source)
    now = _now()
    rule = Rule(
        rule_id=str(uuid.uuid4()),
        name=name,
        kind=kind,
        source=source,
        status=status,
        class_uri=class_uri,
        property=property,
        description=description,
        spec=spec or {},
        turtle=turtle,
        created_at=now,
        updated_at=now,
    )

    def _apply(rules: list[Rule]) -> None:
        # Re-check the name conflict against FRESH state on every CAS retry, so a
        # concurrently-created same-name rule is detected rather than clobbered.
        if any(_same_name(c.name, name) for c in rules):
            raise RuleConflictError(f"a Rule named {name!r} already exists")
        rules.append(rule)

    _mutate_and_save(namespace, _apply)
    return rule


def update_rule(namespace: str, rule_id: str, *, expected_updated_at: str | None = None, **fields: Any) -> Rule:
    """Patch a Rule, changing only provided (non-None) fields.

    Reviewing an inferred/imported Rule = passing ``status`` ACTIVE or DISABLED.

    ``expected_updated_at`` is the ``updated_at`` the caller loaded. When given and
    the stored rule has changed since, the update is refused with RuleStaleError.
    Without it the update applies to whatever is stored.
    """

    def _apply(rules: list[Rule]) -> Rule:
        # Re-find the target in FRESH state on each CAS retry so we patch the
        # latest version and never resurrect a concurrently-deleted rule.
        target: Rule | None = None
        for c in rules:
            if c.rule_id == rule_id:
                target = c
                break
        if target is None:
            raise RuleNotFoundError(rule_id)
        # Checked on every CAS retry, so a writer that commits between our read
        # and our write is caught too.
        if expected_updated_at is not None and target.updated_at != expected_updated_at:
            raise RuleStaleError()

        if (new_name := fields.get("name")) is not None:
            if any(_same_name(c.name, new_name) and c.rule_id != rule_id for c in rules):
                raise RuleConflictError(f"a Rule named {new_name!r} already exists")
            target.name = new_name
        spec_field = fields.get("spec")
        # A spec in an update is merged over the stored one, so a partial spec (one
        # field changed, or ``enabled`` left out) keeps the rest of the rule's logic.
        merged_spec = {**(target.spec or {}), **spec_field} if isinstance(spec_field, dict) else None
        validate_rule_content(fields.get("turtle"), merged_spec)
        # Refuse only an update that breaks logic that compiled before it.
        had_definition = _has_definition(target) and _definition_problem(target) is None
        for attr in ("class_uri", "property", "description", "turtle"):
            if (val := fields.get(attr)) is not None:
                setattr(target, attr, val)
        # `spec` is tri-state: absent = unchanged; a dict = merge over the stored
        # spec; the _CLEAR sentinel = drop the stored spec (used when an edited
        # Turtle supersedes it, so the engine won't recompile from a now-stale
        # spec at publish).
        spec_val = fields.get("spec", _UNCHANGED)
        if spec_val is _CLEAR:
            target.spec = {}
        elif merged_spec is not None:
            target.spec = merged_spec
        if had_definition and (reason := _definition_problem(target)):
            raise RuleValidationError(f"this update would leave the rule without working logic: {reason}")
        if (status := fields.get("status")) is not None:
            _validate(target.kind, target.source, status)
            target.status = status
        target.updated_at = _now()
        return target

    return _mutate_and_save(namespace, _apply)


def _has_definition(rule: Rule) -> bool:
    """Whether the rule carries logic (Turtle or a spec), not only a description."""
    return bool((rule.turtle or "").strip()) or bool(rule.spec)


def _definition_problem(rule: Rule) -> str | None:
    """Why the rule's stored logic can no longer be compiled, or None when it can."""
    from coa_ontology.validation.shapes.config import PropertyConstraint

    if (rule.turtle or "").strip():
        return None
    if not rule.spec:
        return "it would have no spec and no SHACL"
    source = _SOURCE_TO_CONSTRAINT_SOURCE.get(rule.source, rule.source)
    try:
        PropertyConstraint(**{**rule.spec, "source": source, "enabled": True})
    except Exception as e:  # noqa: BLE001 — pydantic ValidationError / TypeError on unknown fields
        errors = getattr(e, "errors", None)
        if callable(errors):
            fields = sorted({".".join(str(p) for p in err.get("loc", ())) for err in errors()})
            return f"the spec is not valid ({', '.join(f for f in fields if f) or type(e).__name__})"
        return f"the spec is not valid ({type(e).__name__})"
    return None


def delete_rule(namespace: str, rule_id: str) -> None:
    """Delete a Rule by id, or raise RuleNotFoundError."""

    def _apply(rules: list[Rule]) -> Rule:
        deleted = next((c for c in rules if c.rule_id == rule_id), None)
        if deleted is None:
            raise RuleNotFoundError(rule_id)
        rules[:] = [c for c in rules if c is not deleted]  # mutate in place so the CAS helper serializes it
        return deleted

    deleted = _mutate_and_save(namespace, _apply)
    if deleted.source == SOURCE_INFERRED:
        # A steward deleted a suggestion: the next Infer must not bring it back.
        # The delete has committed, so a failure to record this must not fail it.
        try:
            dismiss_inferred(namespace, [deleted.name])
        except Exception:  # noqa: BLE001 - the rule is already deleted
            _log.warning("rules_dismiss_record_failed", namespace=namespace, rule_name=deleted.name, exc_info=True)


# Names of inferred rules a steward deleted, so a later Infer skips them. A
# separate object: the rules document's writer rewrites only the rule list.
_DISMISSED_ARTIFACT = "rules/dismissed.json"


def _dismissed_key(namespace: str) -> str:
    return f"{_S3_PREFIX}/{namespace}/{_DISMISSED_ARTIFACT}"


class DismissedUnreadableError(RuntimeError):
    """The dismissed-rules document exists but can't be read, so it must not be overwritten."""


def _read_dismissed(namespace: str) -> set[str]:
    """The stored dismissed names; raises DismissedUnreadableError for a document that won't parse."""
    raw = dynamo_store._get_s3_text(_dismissed_key(namespace))
    if not raw:
        return set()
    try:
        return {str(n) for n in json.loads(raw).get("names", [])}
    except (json.JSONDecodeError, AttributeError) as e:
        raise DismissedUnreadableError(f"the dismissed-rules document for {namespace!r} can't be read") from e


def dismissed_inferred(namespace: str) -> set[str]:
    """The normalized names of the inferred rules stewards deleted in ``namespace``."""
    try:
        return _read_dismissed(namespace)
    except DismissedUnreadableError:
        _log.warning("rules_dismissed_unreadable", namespace=namespace, exc_info=True)
        return set()


def dismiss_inferred(namespace: str, names: list[str]) -> None:
    """Record inferred rule names a later Infer must skip (compare-and-swap write).

    An unreadable existing document is not replaced, since that would drop every
    earlier dismissal; the error is raised instead.
    """
    key = _dismissed_key(namespace)
    last_exc: Exception | None = None
    for attempt in range(_RMW_MAX_ATTEMPTS):
        etag = _current_etag(key)
        current = _read_dismissed(namespace)
        updated = current | {normalized_name(n) for n in names}
        if updated == current:
            return
        body = json.dumps({"version": 1, "names": sorted(updated)}).encode("utf-8")
        try:
            _put_json_conditional(key, body, etag)
            return
        except Exception as e:  # noqa: BLE001 - retry only on a CAS conflict
            if not _is_precondition_failed(e):
                raise
            last_exc = e
            time.sleep(random.uniform(0.05, 0.2) * (attempt + 1))
    raise RuleConcurrencyError(f"could not record dismissed rules for namespace {namespace!r}") from last_exc


def normalized_name(name: str) -> str:
    """A rule name with case, punctuation and spacing differences removed."""
    return " ".join(re.sub(r"[^\w]+", " ", (name or "").casefold()).split())


def _fingerprint(c: Rule) -> str:
    """Content identity of a Rule, independent of id/status/timestamps.

    Two rules with the same fingerprint are the *same* rule definition, so a
    re-import of one that's already been handled (approved, pending, or rejected)
    must NOT be suggested again. Spec is normalized (sorted keys) and turtle is
    whitespace-collapsed so cosmetic differences don't read as a real change.
    """
    turtle_norm = " ".join((c.turtle or "").split())
    spec_norm = json.dumps(c.spec or {}, sort_keys=True, separators=(",", ":"))
    parts = [
        (c.kind or "").strip(),
        (c.class_uri or "").strip(),
        (c.property or "").strip(),
        turtle_norm,
        spec_norm,
    ]
    if not _has_definition(c):
        # With no logic, the name and description ARE the rule: two CSV rows on
        # the same property are two rules, not one.
        parts += [normalized_name(c.name), " ".join((c.description or "").split())]
    basis = "\u0001".join(parts)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


_SHACL_NS = "http://www.w3.org/ns/shacl#"
# Value components compared across formats: (SHACL predicate local name).
_ATOM_PREDICATES = (
    "minCount",
    "maxCount",
    "minExclusive",
    "minInclusive",
    "maxExclusive",
    "maxInclusive",
    "minLength",
    "maxLength",
    "datatype",
    "pattern",
    "hasValue",
    "class",
    "in",
)


def _local(value: object) -> str:
    """The local name of an IRI or prefixed name (after the last ``#``, ``/`` or ``:``), case-folded."""
    text = str(value or "").strip()
    return re.split(r"[#/:]", text)[-1].casefold() if text else ""


def _norm_value(value: object) -> str:
    """A component value in a form both a spec and Turtle give the same way.

    SHACL compares literals case-sensitively (``sh:pattern``, ``sh:in``,
    ``sh:hasValue``), so a literal keeps its lexical form (stripped); only an
    IRI is reduced to its lowercased local name, and a number goes through
    ``Decimal``.
    """
    if isinstance(value, URIRef):
        return _local(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value).strip()
    try:
        return format(Decimal(text).normalize(), "f")
    except (InvalidOperation, ValueError):
        return text


def _spec_atoms(rule: Rule) -> frozenset[tuple[str, str, str]]:
    """(property, component, value) facts of a spec-based value rule."""
    spec = rule.spec or {}
    ctype = str(spec.get("constraint_type") or "").strip().lower()
    params = spec.get("params") or {}
    prop = _local(spec.get("property_path") or rule.property or spec.get("property_name"))
    if not prop or not isinstance(params, dict):
        return frozenset()
    atoms: set[tuple[str, str, str]] = set()
    if ctype == "required":
        atoms.add((prop, "mincount", "1"))
    elif ctype == "positive":
        atoms.add((prop, "minexclusive", _norm_value(params.get("min_exclusive", 0))))
    elif ctype == "datatype" and params.get("xsd_type"):
        atoms.add((prop, "datatype", _local(params["xsd_type"])))
    elif ctype == "pattern" and params.get("regex"):
        atoms.add((prop, "pattern", _norm_value(params["regex"])))
    elif ctype == "enum":
        values = params.get("values") or params.get("allowed_values") or []
        if isinstance(values, list) and values:
            atoms.add((prop, "in", "|".join(sorted(_norm_value(v) for v in values))))
    elif ctype == "reference" and params.get("target_class"):
        atoms.add((prop, "class", _local(params["target_class"])))
    for key, comp in (("min_inclusive", "mininclusive"), ("max_inclusive", "maxinclusive")):
        if params.get(key) is not None:
            atoms.add((prop, comp, _norm_value(params[key])))
    return frozenset(atoms)


def _turtle_atoms(turtle: str) -> frozenset[tuple[str, str, str]]:
    """(property, component, value) facts of the property shapes in ``turtle``."""
    try:
        g = Graph().parse(data=turtle, format="turtle")
    except Exception:  # noqa: BLE001 — unparseable Turtle has no comparable facts
        return frozenset()
    sh = Namespace(_SHACL_NS)
    atoms: set[tuple[str, str, str]] = set()
    for shape, path in g.subject_objects(sh.path):
        prop = _local(path)
        for name in _ATOM_PREDICATES:
            for value in g.objects(shape, sh[name]):
                if name == "in":
                    items = sorted(_norm_value(v) for v in Collection(g, value))
                    atoms.add((prop, "in", "|".join(items)))
                else:
                    atoms.add((prop, name.casefold(), _norm_value(value)))
    return frozenset(atoms)


def semantic_key(rule: Rule) -> tuple[str, frozenset[tuple[str, str, str]]] | None:
    """What a value rule checks, comparable across Turtle, spec and file formats.

    ``(target class local name, {(property, component, value)})``, or None when
    nothing comparable can be read (cross-field rules, rules with no logic).
    """
    if rule.kind == KIND_CROSS_FIELD:
        return None
    atoms = _turtle_atoms(rule.turtle or "") if (rule.turtle or "").strip() else _spec_atoms(rule)
    if not atoms:
        return None
    target = _local(rule.class_uri)
    if not target and (rule.turtle or "").strip():
        found = re.search(r"targetClass\s+<?([^\s>;]+)", rule.turtle or "")
        target = _local(found.group(1)) if found else ""
    return target, atoms


def _near_duplicate(rule: Rule, existing: list[Rule], keys: list[tuple[str, frozenset] | None]) -> Rule | None:
    """An existing rule ``rule`` repeats under another form or a near-identical name."""
    key = semantic_key(rule)
    if key is not None:
        for other, other_key in zip(existing, keys, strict=True):
            if other_key is None or other_key[1] != key[1]:
                continue
            if key[0] != other_key[0]:
                # A rule with no class is not the same rule as one with a class.
                continue
            if other.name == rule.name and other.kind == rule.kind:
                # The same rule edited: the changed re-import branch handles it.
                continue
            return other
    if not _has_definition(rule):
        # A rule with no logic yet (a CSV row, a document draft) is the same rule
        # as one with its name and kind.
        name = normalized_name(rule.name)
        for other in existing:
            if other.kind == rule.kind and normalized_name(other.name) == name and other.name != rule.name:
                return other
    return None


@dataclass
class ImportReconcileResult:
    """Outcome of reconciling an imported batch against the existing store."""

    added: int = 0  # genuinely new rules, added as pending_review
    skipped_unchanged: int = 0  # identical to a rule already in the store
    changed: int = 0  # same name+kind but a different definition -> added
    # as a NEW pending rule so the human can supersede
    # Rules that repeat an existing one in another form (another file format, a
    # differently written name): skipped, named here.
    near_duplicates: list[str] = field(default_factory=list)

    @property
    def total_pending(self) -> int:
        """New + changed rules — i.e. everything added as pending_review."""
        return self.added + self.changed


def add_rules(namespace: str, rules_to_add: list[Rule]) -> int:
    """Append a batch of Rules (used by infer), returning the count added.

    De-dups by name against the existing store (name collisions are skipped).
    A rule whose pattern RE2 cannot run is skipped too, the same check create
    and update apply. Import uses :func:`reconcile_imported_rules` instead,
    which is content-aware.
    """
    usable: list[Rule] = []
    for c in rules_to_add:
        try:
            _validate_spec_pattern(c.spec)
        except RuleValidationError:
            _log.warning("rules_add_skipped_unusable_pattern", namespace=namespace, rule_name=c.name)
            continue
        usable.append(c)

    # Inferred rules a steward deleted are not suggested again.
    dismissed = dismissed_inferred(namespace) if any(c.source == SOURCE_INFERRED for c in usable) else set()

    def _apply(existing: list[Rule]) -> int:
        # Re-dedup against FRESH state each CAS retry so a name added by a
        # concurrent writer is still skipped.
        names = {normalized_name(c.name) for c in existing}
        added = 0
        for c in usable:
            key = normalized_name(c.name)
            if key in names or (c.source == SOURCE_INFERRED and key in dismissed):
                continue
            existing.append(c)
            names.add(key)
            added += 1
        return added

    return _mutate_and_save(namespace, _apply)


def reconcile_imported_rules(namespace: str, incoming: list[Rule]) -> ImportReconcileResult:
    """Merge an imported batch against the store by CONTENT, not just by name.

    Policy (answers "what happens on re-import?"):
      - Identical definition already present (any status — active, pending, or
        rejected) -> skip. We never re-suggest something already handled.
      - Same (name, kind) but a different definition -> the file changed. Add it
        as a NEW pending_review rule rather than silently overwriting the
        approved/rejected one; the reviewer decides whether it supersedes.
      - Otherwise -> genuinely new, add as pending_review.
    """

    def _apply(existing: list[Rule]) -> ImportReconcileResult:
        # Rebuild the fingerprint/name-kind indexes from FRESH state on each CAS
        # retry so a concurrently-imported identical rule is still skipped.
        fps = {_fingerprint(c) for c in existing}
        by_name_kind: dict[tuple[str, str], list[Rule]] = {}
        for c in existing:
            by_name_kind.setdefault((c.name, c.kind), []).append(c)

        keys = [semantic_key(c) for c in existing]
        result = ImportReconcileResult()
        for c in incoming:
            fp = _fingerprint(c)
            if fp in fps:
                result.skipped_unchanged += 1
                continue
            if (twin := _near_duplicate(c, existing, keys)) is not None:
                result.near_duplicates.append(f"{c.name!r} repeats {twin.name!r}")
                continue
            keys.append(semantic_key(c))
            if (c.name, c.kind) in by_name_kind:
                # name reused but definition differs -> treat as a changed re-import
                result.changed += 1
            else:
                result.added += 1
            existing.append(c)
            fps.add(fp)
            by_name_kind.setdefault((c.name, c.kind), []).append(c)
        return result

    return _mutate_and_save(namespace, _apply)


# ── Projection to ConstraintConfig for SHACL publication ─────────────────


def to_constraint_config(rules: list[Rule]) -> tuple[Any, list[str], list[str]]:
    """Project ACTIVE rules into (ConstraintConfig, custom_shapes, custom_rules).

    - constraint-kind rules with a spec -> PropertyConstraint grouped by class_uri
    - any rule carrying raw ``turtle`` -> appended to custom_shapes (constraint)
      or custom_rules (rule), matching the proposal accept-path semantics.
    Only ACTIVE rules are included (the publish contract).
    """
    from coa_ontology.validation.shapes.config import (
        ClassConstraints,
        ConstraintConfig,
        PropertyConstraint,
    )

    by_uri: dict[str, ClassConstraints] = {}
    custom_shapes: list[str] = []
    custom_rules: list[str] = []

    for c in rules:
        if c.status != STATUS_ACTIVE:
            continue
        # A rule must contribute EXACTLY ONE enforcement artifact.
        # When a rule carries materialized ``turtle`` (e.g. a generated rule whose
        # SHACL was hand-edited), that Turtle is authoritative and SUPERSEDES the
        # stored spec — compiling both double-enforces the rule and, worse, lets a
        # stale spec diverge from the edited Turtle. update_rule offers the _CLEAR
        # sentinel to drop the spec on edit, but we must not depend on caller
        # discipline (legacy rows / direct writes): if turtle is present, skip spec.
        if c.turtle and c.turtle.strip():
            (custom_rules if c.kind == KIND_CROSS_FIELD else custom_shapes).append(c.turtle.strip())
            continue
        if not c.spec:
            continue
        # Map the store-side source onto a ConstraintSource the shared
        # PropertyConstraint model accepts (IMPORTED has no enum member there).
        # A rule only reaches this point when it is ACTIVE, and ACTIVE means
        # "enforce" — so force enabled=True, overriding any stale enabled:false
        # carried in the spec. (Disabled/archived rules never get here; status
        # is the single gate, the spec's enabled flag must not silently suppress
        # an active rule.)
        mapped_source = _SOURCE_TO_CONSTRAINT_SOURCE.get(c.source, c.source)
        spec_fields = {**c.spec, "source": mapped_source, "enabled": True}
        # spec is a PropertyConstraint-shaped dict. Group under its class_uri.
        try:
            pc = PropertyConstraint(**spec_fields)
        except Exception as e:  # noqa: BLE001 — skip malformed, keep publishing the rest
            # A genuinely malformed spec is still skipped, but LOUDLY — one
            # warning per skipped rule so a publish never silently drops intent.
            _log.warning(
                "rules publish: skipping rule %s (source=%s): invalid spec (%s)",
                c.rule_id,
                c.source,
                type(e).__name__,
            )
            continue
        uri = c.class_uri or ""
        if uri not in by_uri:
            by_uri[uri] = ClassConstraints(class_uri=uri, class_name=uri.rsplit("#", 1)[-1], constraints=[])
        by_uri[uri].constraints.append(pc)

    return ConstraintConfig(classes=list(by_uri.values())), custom_shapes, custom_rules


def compile_rule_to_turtle(namespace: str, rule: Rule) -> str:
    """Compile a SINGLE rule into its SHACL (Turtle) fragment, on demand.

    Used by the UI to show an editable SHACL view of a spec-based rule (e.g. an
    inferred one) that has no materialized ``turtle`` yet — the Turtle is
    normally only produced at publish. Reuses the exact same compilers as
    ``compile_and_publish`` so what the user edits matches what gets enforced.

    - A rule already carrying ``turtle`` is returned verbatim (nothing to do).
    - Otherwise its spec is projected and compiled; rule-kind rules go through
      the rules compiler, constraint-kind through the constraints compiler.
    - Compiles the rule AS IF active (status is irrelevant to the shape output);
      the stored status is not mutated.

    Raises ``RuleValidationError`` if the namespace has no registered ontology
    (needed for the URI prefix) or the spec can't be compiled to anything.
    """
    from coa_ontology.validation.shapes.config import compile_rules_to_shacl, compile_to_shacl

    if rule.turtle and rule.turtle.strip():
        return rule.turtle.strip()

    resolved = resolve_namespace_ontology(namespace)
    if not resolved:
        raise RuleValidationError(f"namespace {namespace!r} has no registered ontology to compile against")
    _ontology_id, uri_prefix = resolved

    # Project a transient ACTIVE copy so to_constraint_config includes it,
    # without mutating the stored rule.
    transient = replace(rule, status=STATUS_ACTIVE)
    config, custom_shapes, custom_rules = to_constraint_config([transient])

    if rule.kind == KIND_CROSS_FIELD:
        ttl = compile_rules_to_shacl(
            config, uri_prefix, custom_rules_turtle="\n\n".join(custom_rules) if custom_rules else None
        )
    else:
        ttl = compile_to_shacl(config, uri_prefix, custom_turtle="\n\n".join(custom_shapes) if custom_shapes else None)

    if not ttl.strip():
        raise RuleUnderSpecifiedError("this rule could not be compiled to SHACL — its spec is under-specified")
    return ttl.strip()


# ── Namespace ontology resolution (decouples from proposals) ─────────────


def resolve_namespace_ontology(namespace: str) -> tuple[str, str] | None:
    """Return ``(ontology_id, uri_prefix)`` for the namespace's current ontology.

    None if the namespace has no registered ontology yet.

    Sourced from the ontology registry (NOT a proposal), which is what makes the
    Rules publish/infer paths standalone. uri_prefix mirrors the accept path:
    ``ontology_id`` as-is if it ends in ``#``/``/``, else ``ontology_id + '#'``.
    """
    ontologies = dynamo_store.list_ontologies_registry(namespace)
    if not ontologies:
        return None
    # Prefer the most recently updated registered ontology.
    chosen = sorted(
        ontologies,
        key=lambda o: o.get("updated_at") or o.get("created_at") or "",
        reverse=True,
    )[0]
    ontology_id = chosen.get("ontology_id") or chosen.get("uri")
    if not ontology_id:
        return None
    uri_prefix = ontology_id if ontology_id.endswith(("#", "/")) else ontology_id + "#"
    return ontology_id, uri_prefix


def read_namespace_ontology_turtle(namespace: str) -> str | None:
    """Read the namespace's published ontology Turtle (``latest/ontology.ttl``).

    This is the standalone infer context — the same artifact the VKG consumes,
    sourced from S3 rather than a proposal's ``ontology_turtle``. Returns None if
    the namespace has not published an ontology yet.
    """
    key = f"{_S3_PREFIX}/{namespace}/latest/ontology.ttl"
    return dynamo_store._get_s3_text(key)


class RulePublishError(RuntimeError):
    """Writing the published artifacts failed."""


class RulePublishConflictError(RuntimeError):
    """Another publish changed the published artifacts while this one compiled."""


# SHACL predicates that make a rule check something. A compiled rule with none
# of these (only a path, a name or a message) enforces nothing.
_CHECK_PREDICATES = frozenset(
    "http://www.w3.org/ns/shacl#" + p
    for p in (
        "datatype",
        "class",
        "nodeKind",
        "minCount",
        "maxCount",
        "minInclusive",
        "maxInclusive",
        "minExclusive",
        "maxExclusive",
        "minLength",
        "maxLength",
        "pattern",
        "languageIn",
        "uniqueLang",
        "equals",
        "disjoint",
        "lessThan",
        "lessThanOrEquals",
        "not",
        "and",
        "or",
        "xone",
        "node",
        "qualifiedValueShape",
        "closed",
        "hasValue",
        "in",
        "sparql",
        "rule",
    )
)


def _check_count(ttl: str) -> int:
    """How many enforcing triples ``ttl`` carries (0 = the rule checks nothing)."""
    if not ttl.strip():
        return 0
    g = Graph().parse(data=ttl, format="turtle")
    return sum(1 for _s, p, _o in g if str(p) in _CHECK_PREDICATES)


def _compile_one(rule: Rule, uri_prefix: str) -> str:
    """Compile one ACTIVE rule on its own; returns its Turtle ('' when it yields nothing)."""
    from coa_ontology.validation.shapes.config import compile_rules_to_shacl, compile_to_shacl

    config, custom_shapes, custom_rules = to_constraint_config([rule])
    if custom_shapes or custom_rules:
        return (custom_shapes or custom_rules)[0]
    if rule.kind == KIND_CROSS_FIELD:
        return compile_rules_to_shacl(config, uri_prefix)
    return compile_to_shacl(config, uri_prefix)


def _publish_skip_reason(rule: Rule, ttl: str) -> str | None:
    """Why an ACTIVE rule will not be enforced, or None when it will."""
    regex = _spec_regex(rule.spec)
    if not (rule.turtle and rule.turtle.strip()) and regex is not None and (reason := check_pattern(regex)):
        return f"its pattern cannot be used ({reason})"
    if rule.turtle and rule.turtle.strip():
        try:
            screen_shapes_turtle(rule.turtle)
        except UnsafeShapesError as e:
            return f"its definition is no longer allowed ({e})"
    if _check_count(ttl) == 0:
        return "it has no runnable definition, so it checks nothing"
    return None


def _unchecked_components(ttl: str) -> list[str]:
    """The constraint components in a value rule that serve never evaluates on query results.

    Serve keeps a property shape only when it carries a component from
    ``_SERVE_CHECKED_PREDICATES`` (and a ``sh:path``), and keeps a node shape's own
    components only when the node shape owns such a property shape. Everything a kept
    shape carries runs, except ``sh:class`` / ``sh:nodeKind``, which serve drops
    from every shape; everything else is dropped. This lists, as ``sh:<name>``,
    the checking components serve drops.
    """
    if not ttl.strip():
        return []
    g = Graph().parse(data=ttl, format="turtle")
    unchecked: set[str] = set()
    kept_owners: set = set()
    for prop_shape in set(g.objects(None, _SH.property)):
        checks = {str(p) for p in g.predicates(prop_shape)} & _CHECK_PREDICATES
        if next(g.objects(prop_shape, _SH.path), None) is not None and checks & _SERVE_CHECKED_PREDICATES:
            kept_owners.update(g.subjects(_SH.property, prop_shape))
            unchecked |= checks & _SERVE_DROPPED_FROM_KEPT
        else:
            unchecked |= checks
    for owner in set(g.subjects(_SH.property, None)) | set(g.subjects(_SH.targetClass, None)):
        owner_checks = {str(p) for p in g.predicates(owner)} & _CHECK_PREDICATES
        unchecked |= owner_checks if owner not in kept_owners else owner_checks & _SERVE_DROPPED_FROM_KEPT
    return sorted("sh:" + p.rsplit("#", 1)[-1] for p in unchecked)


def _unchecked_cross_field(ttl: str) -> list[str]:
    """Every checking component of a cross-field rule, as ``sh:<name>`` (used when none of them runs)."""
    g = Graph().parse(data=ttl, format="turtle") if ttl.strip() else Graph()
    return sorted({"sh:" + str(p).rsplit("#", 1)[-1] for _s, p, _o in g if str(p) in _CHECK_PREDICATES}) or [
        "its checks"
    ]


def _merged_turtle(parts: list[str]) -> str:
    """Merge Turtle documents, each parsed on its own so blank-node labels never collide."""
    parts = [p for p in parts if p and p.strip()]
    if not parts:
        return ""
    return blank_node_safe_merge(parts).serialize(format="turtle")


_SH = Namespace("http://www.w3.org/ns/shacl#")
# Components serve drops even from the shapes it keeps.
_SERVE_DROPPED_FROM_KEPT = frozenset(str(p) for p in _ROW_UNCHECKABLE)


def _trial_data(shapes: Graph) -> Graph:
    """One instance per ``sh:targetClass``, carrying a dummy value for every plain ``sh:path``.

    pyshacl reads a constraint's parameters only when the shape has a focus
    node, so a trial run over an empty graph never rejects a bad parameter
    (``sh:minCount "x"``). Violations on this data are expected and ignored.
    """
    data = Graph()
    paths = sorted({p for p in shapes.objects(None, _SH.path) if isinstance(p, URIRef)}, key=str)
    classes = sorted({c for c in shapes.objects(None, _SH.targetClass) if isinstance(c, URIRef)}, key=str)
    for i, cls in enumerate(classes):
        node = URIRef(f"urn:coa:trial:{i}")
        data.add((node, RDF.type, cls))
        for path in paths:
            data.add((node, path, Literal("x")))
    return data


# pyshacl's meta-shapes report: one block per finding, with the rule term at fault.
_REPORT_PATH = re.compile(r"Result Path: (\S+)")
_REPORT_MESSAGE = re.compile(r"Message: ([^\n]+)")


def _load_failure_reason(e: Exception) -> str:
    """A short reason a rule could not be loaded, from pyshacl's error."""
    text = str(e)
    findings: list[str] = []
    for block in text.split("Constraint Violation")[1:]:
        path, message = _REPORT_PATH.search(block), _REPORT_MESSAGE.search(block)
        if path and message:
            finding = f"{path.group(1)}: {message.group(1).strip()}"
            if finding not in findings:
                findings.append(finding)
    if findings:
        return "it is not valid SHACL (" + "; ".join(findings[:3]) + ")"
    return f"it could not be loaded ({type(e).__name__})"


def _trial_load_reason(ttl: str, *, advanced: bool) -> str | None:
    """Why ``ttl`` cannot be loaded the way serve will load it, or None when it can.

    Screens it, checks it against the SHACL meta-shapes, and runs it over
    :func:`_trial_data` so every constraint is actually built.
    """
    if not ttl.strip():
        return None
    try:
        shapes = screen_shapes_turtle(ttl)
        shacl_validate(
            data_graph=_trial_data(shapes),
            shacl_graph=shapes,
            advanced=advanced,
            inference="none",
            meta_shacl=True,
        )
    except UnsafeShapesError as e:
        return f"its definition is not allowed ({e})"
    except Exception as e:  # noqa: BLE001 — any load failure means serve could not load it either
        return _load_failure_reason(e)
    return None


def _trial_load(ttl: str, *, advanced: bool) -> None:
    """Load and run ``ttl`` the way serve will; 422 when it can't."""
    if reason := _trial_load_reason(ttl, advanced=advanced):
        raise RuleValidationError(f"the published rules could not be loaded: {reason}; nothing was published")


# Object metadata on the published artifacts: who wrote them, and why they
# were emptied. Lets the Rules page tell rules it published from rules applied
# another way (a proposal accept), and an ontology that was deleted from one that
# never existed.
_PUBLISHED_BY = "published-by"
_PUBLISHED_BY_RULES = "rules-page"
_CLEARED_REASON = "cleared-reason"
_PUBLISHED_ARTIFACT = "rules/published.json"
ONTOLOGY_DELETED = "ontology-deleted"


def _published_key(namespace: str) -> str:
    return f"{_S3_PREFIX}/{namespace}/{_PUBLISHED_ARTIFACT}"


def _record_published_etags(namespace: str, etags: dict[str, str | None]) -> None:
    """Record the ETag each Rules-page publish wrote, per artifact.

    Best effort: the publish has already succeeded, so a failed record is logged
    and the Rules page then has less to compare against.
    """
    try:
        body = json.dumps({"version": 1, "etags": {a: e for a, e in etags.items() if e}}).encode("utf-8")
        dynamo_store._get_s3().put_object(
            Bucket=dynamo_store._S3_BUCKET, Key=_published_key(namespace), Body=body, ContentType="application/json"
        )
    except Exception:  # noqa: BLE001 — the artifacts are written; see the docstring
        _log.warning("rules_published_etags_not_recorded", namespace=namespace, exc_info=True)


def _read_published_etags(namespace: str) -> dict[str, str]:
    """The ETags the last Rules-page publish wrote; empty when none is recorded or it can't be read."""
    try:
        raw = dynamo_store._get_s3_text(_published_key(namespace))
        etags = json.loads(raw).get("etags", {}) if raw else {}
        return {str(a): str(e) for a, e in etags.items()} if isinstance(etags, dict) else {}
    except Exception:  # noqa: BLE001 — no record is "unknown", which shows no notice
        _log.warning("rules_published_etags_unreadable", namespace=namespace, exc_info=True)
        return {}


def published_rules_state(namespace: str) -> dict[str, bool]:
    """What the namespace's published artifacts say, for the Rules page.

    ``publishedOutsideRules``: an artifact holds rules another writer published.
    That is so when its metadata names another publisher, or, with no publisher
    named, when the ETag the last Rules-page publish recorded no longer matches
    (a proposal accept wrote it since). An artifact with neither metadata nor a
    record (published before either existed) is unknown and shows no notice.
    ``ontologyRemoved``: the Rules page emptied them because the namespace's
    last ontology was deleted.
    """
    outside = removed = False
    recorded = _read_published_etags(namespace)
    s3 = dynamo_store._get_s3()
    for artifact in (ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES):
        try:
            head = s3.head_object(Bucket=dynamo_store._S3_BUCKET, Key=_latest_key(namespace, artifact))
        except Exception as e:  # noqa: BLE001 - "not found" skips; any other error is logged and skipped
            # Skipping keeps the Rules page list loading on a transient S3 or permission error.
            resp = getattr(e, "response", None)
            if isinstance(resp, dict) and str(resp.get("Error", {}).get("Code") or "") in _MISSING_OBJECT_CODES:
                continue
            _log.warning("rules_published_state_unreadable", namespace=namespace, artifact=artifact, exc_info=True)
            continue
        meta = {str(k).lower(): str(v) for k, v in (head.get("Metadata") or {}).items()}
        if meta.get(_CLEARED_REASON) == ONTOLOGY_DELETED:
            removed = True
        has_rules = int(head.get("ContentLength") or 0) > len(_EMPTY_RULES_ARTIFACT.encode("utf-8"))
        publisher = meta.get(_PUBLISHED_BY)
        if not has_rules:
            continue
        other_publisher = bool(publisher) and publisher != _PUBLISHED_BY_RULES
        changed_since_recorded = (
            not publisher and bool(recorded.get(artifact)) and recorded[artifact] != head.get("ETag")
        )
        if other_publisher or changed_since_recorded:
            outside = True
    return {"publishedOutsideRules": outside, "ontologyRemoved": removed}


def _latest_key(namespace: str, artifact: str) -> str:
    return f"{_S3_PREFIX}/{namespace}/latest/{artifact}"


_ArtifactState = tuple[str | None, str | None, dict[str, str]]


def _read_artifact_state(namespace: str, artifacts: list[str]) -> dict[str, _ArtifactState]:
    """``{artifact: (etag, body, metadata)}`` for each published artifact; ``(None, None, {})`` when absent.

    The ETag is read before the body, so a change in between makes the later
    conditional write fail instead of being missed. ``metadata`` is the object's
    user metadata, which a restore writes back.
    """
    state: dict[str, _ArtifactState] = {}
    for artifact in artifacts:
        key = _latest_key(namespace, artifact)
        head = _head_object(key)
        etag = head.get("ETag") if head else None
        meta = {str(k): str(v) for k, v in ((head or {}).get("Metadata") or {}).items()}
        state[artifact] = (etag, dynamo_store._get_s3_text(key) if etag else None, meta)
    return state


def _conditional_put(key: str, body: bytes, etag: str | None, metadata: dict[str, str] | None = None) -> str | None:
    """Put ``body`` only if ``key`` still has ``etag`` (or is still absent); return the new ETag."""
    condition: dict[str, Any] = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
    if metadata:
        condition["Metadata"] = metadata
    resp = dynamo_store._get_s3().put_object(
        Bucket=dynamo_store._S3_BUCKET, Key=key, Body=body, ContentType="text/turtle", **condition
    )
    return (resp or {}).get("ETag")


def _restore(
    key: str, prior: str | None, written_etag: str | None, prior_metadata: dict[str, str] | None = None
) -> bool:
    """Put back what ``key`` held before this publish, with its metadata; True when that worked.

    Skipped (False) when another writer has replaced our write since, so a
    concurrent success is never overwritten.
    """
    s3 = dynamo_store._get_s3()
    try:
        if written_etag is not None and _current_etag(key) != written_etag:
            return False
        if prior is None:
            s3.delete_object(Bucket=dynamo_store._S3_BUCKET, Key=key)
        else:
            condition: dict[str, Any] = {"IfMatch": written_etag} if written_etag else {}
            if prior_metadata:
                condition["Metadata"] = prior_metadata
            s3.put_object(
                Bucket=dynamo_store._S3_BUCKET,
                Key=key,
                Body=prior.encode("utf-8"),
                ContentType="text/turtle",
                **condition,
            )
    except Exception:  # noqa: BLE001 — reported by the caller's message
        return False
    return True


def _write_artifacts(
    namespace: str,
    bodies: list[tuple[str, str]],
    state: dict[str, _ArtifactState],
    *,
    cleared_reason: str | None = None,
) -> None:
    """Write each (artifact, body) under latest/, conditional on ``state``; on a failure restore.

    ``state`` holds the ETags read before compiling. A write that finds the
    artifact changed since raises :class:`RulePublishConflictError` (retry).
    Each artifact is marked as published from the Rules page (object metadata),
    and with ``cleared_reason`` when it was emptied for that reason.
    """
    metadata = {_PUBLISHED_BY: _PUBLISHED_BY_RULES}
    if cleared_reason:
        metadata[_CLEARED_REASON] = cleared_reason
    written: list[tuple[str, str | None, str | None, dict[str, str]]] = []
    try:
        for artifact, body in bodies:
            key = _latest_key(namespace, artifact)
            etag, prior, prior_meta = state.get(artifact, (None, None, {}))
            new_etag = _conditional_put(key, body.encode("utf-8"), etag, metadata)
            written.append((key, prior, new_etag, prior_meta))
    except Exception as e:
        # a list, not a generator: every artifact is restored even after one fails
        restored = all([_restore(key, prior, new_etag, meta) for key, prior, new_etag, meta in reversed(written)])
        if not restored:
            _log.error("rules_publish_restore_failed", namespace=namespace)
        _log.error("rules_publish_write_failed", namespace=namespace, error=type(e).__name__)
        if _is_precondition_failed(e):
            raise RulePublishConflictError(
                "the published rules were changed by another publish while this one ran; publish again"
            ) from e
        if restored:
            raise RulePublishError("publishing the rules failed; the previously applied rules are unchanged") from e
        raise RulePublishError(
            "publishing the rules failed and the previous rules could not be fully restored; publish again"
        ) from e
    _record_published_etags(
        namespace, {artifact: new_etag for (artifact, _), (_, _, new_etag, _) in zip(bodies, written, strict=True)}
    )


def clear_published_rules(namespace: str) -> None:
    """Publish both rule artifacts empty, so no rule is applied to the namespace.

    Called when the namespace's last ontology is deleted: nothing maps to its
    classes any more, and the rules published against it must stop applying.
    The rules themselves stay in the store.
    """
    artifacts = [ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES]
    state = _read_artifact_state(namespace, artifacts)
    # Nothing published, nothing to stop. This also keeps a namespace delete,
    # which removes the artifacts before its ontologies finish deleting, from
    # getting empty rule files written back under the deleted namespace.
    state = {a: s for a, s in state.items() if s[0] is not None}
    if not state:
        return
    _write_artifacts(namespace, [(a, _EMPTY_RULES_ARTIFACT) for a in state], state, cleared_reason=ONTOLOGY_DELETED)
    _log.info("rules_cleared_after_ontology_delete", namespace=namespace)


# The 422 ``code`` for a publish that would leave no rule applied and was not
# confirmed (``confirmEmpty``).
CONFIRM_EMPTY_CODE = "confirm_empty_required"


class RulePublishEmptyError(RuleValidationError):
    """A publish that would leave no rule applied was not confirmed (``confirmEmpty``)."""

    code = CONFIRM_EMPTY_CODE


def ontology_class_iris(namespace: str) -> frozenset[str] | None:
    """The class IRIs the namespace ontology defines, or None when it can't be read."""
    turtle = read_namespace_ontology_turtle(namespace)
    if not turtle:
        return None
    try:
        g = Graph().parse(data=turtle, format="turtle")
    except Exception:  # noqa: BLE001 — unreadable ontology: no class check
        _log.warning("rules_ontology_unreadable_for_class_check", namespace=namespace)
        return None
    classes = {str(s) for s in g.subjects(RDF.type, OWL.Class)} | {str(s) for s in g.subjects(RDF.type, RDFS.Class)}
    # An ontology that declares no class at all is not checked against.
    return frozenset(classes) or None


def _target_classes(rule: Rule, ttl: str) -> set[str]:
    """The classes a compiled rule targets (``sh:targetClass``, or its class URI)."""
    found: set[str] = set()
    try:
        g = Graph().parse(data=ttl, format="turtle")
        found = {str(o) for o in g.objects(None, _SH.targetClass)}
    except Exception:  # noqa: BLE001 — the trial load reports a broken rule
        pass
    if not found and rule.class_uri:
        found = {rule.class_uri}
    return found


def compile_and_publish(namespace: str, *, confirm_empty: bool = False) -> tuple[int, int, list[str]]:
    """Compile the namespace's ACTIVE Rules and publish the two SHACL artifacts.

    Writes ``constraints_shacl.ttl`` / ``rules_shacl.ttl`` to ``latest/`` — the
    exact artifacts the serve-side runtime validator consumes — decoupled from
    proposal accept. Returns ``(constraints_published, rules_published, warnings)``.

    - With no ACTIVE rules, both artifacts are written empty (no ontology needed),
      so publishing is how a steward stops every applied rule.
    - Each ACTIVE rule is compiled on its own first. One that checks nothing, or
      whose stored definition no longer passes the rule screen, is left out and
      named in ``warnings``, as is one that fails to compile or to load on its
      own (the SHACL meta-shapes and a trial run), and one that loads on its own
      but breaks the merged artifact.
    - Rules that give the same named ``sh:sparql`` / ``sh:rule`` node different
      definitions are left out and named in ``warnings``; the rest publish.
    - Both artifacts are compiled and trial-loaded before either is written.
      Each write is conditional on the ETag read before compiling, so a
      concurrent publish makes this one fail with ``RulePublishConflictError``
      (409, retry). If the second write fails, the first is restored.

    The counts are rules, per artifact: value rules go to the constraints
    artifact and cross-field rules to the rules artifact, whatever SHACL each
    rule's Turtle uses.
    - A value rule with components serve does not evaluate on query results
      (see :func:`_unchecked_components`) is named in ``warnings`` with those
      components; one with no evaluated component at all is not counted.
    """
    artifacts = [ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES]
    state = _read_artifact_state(namespace, artifacts)
    active = [c for c in _load(namespace) if c.status == STATUS_ACTIVE]
    if not active and not confirm_empty:
        raise RulePublishEmptyError(
            "no rule is Active, so publishing would remove every rule currently applied to this namespace; "
            "send confirmEmpty: true to confirm"
        )
    if not active:
        _write_artifacts(namespace, [(a, _EMPTY_RULES_ARTIFACT) for a in artifacts], state)
        _log.info("rules_published", namespace=namespace, constraints=0, rules=0)
        return 0, 0, []

    resolved = resolve_namespace_ontology(namespace)
    if not resolved:
        raise RuleValidationError(f"namespace {namespace!r} has no registered ontology to publish against")
    _ontology_id, uri_prefix = resolved

    warnings: list[str] = []
    publishable: list[Rule] = []
    query_nodes: dict[str, dict[URIRef, frozenset]] = {}
    # Value rules none of whose components serve evaluates: published, but not counted.
    unchecked_rules: set[str] = set()
    # Rules left out because they could not be compiled or loaded.
    load_failures: list[str] = []
    known_classes = ontology_class_iris(namespace)
    for rule in active:
        try:
            ttl = _compile_one(rule, uri_prefix)
            reason = _publish_skip_reason(rule, ttl)
            if not reason and known_classes is not None:
                unknown = sorted(c for c in _target_classes(rule, ttl) if c not in known_classes)
                if unknown:
                    # Nothing maps to a class the ontology lacks, so the rule would never fire.
                    reason = f"the ontology has no class {', '.join(unknown)}"
            if not reason and (load_reason := _trial_load_reason(ttl, advanced=rule.kind == KIND_CROSS_FIELD)):
                reason = load_reason
                load_failures.append(rule.rule_id)
        except Exception as e:  # noqa: BLE001 — ValueError / rdflib's BadSyntax (a SyntaxError) / serializer errors
            reason = f"it could not be compiled ({str(e) or type(e).__name__})"
            load_failures.append(rule.rule_id)
        if reason:
            warnings.append(f"rule {rule.name!r} ({rule.rule_id}) was not published: {reason}")
            continue
        if rule.kind != KIND_CROSS_FIELD and (unchecked := _unchecked_components(ttl)):
            # Never silent: name what serve will not check on query results.
            warnings.append(
                f"rule {rule.name!r} ({rule.rule_id}): {', '.join(unchecked)} "
                f"{'is' if len(unchecked) == 1 else 'are'} not checked on query results"
            )
            if not value_rule_checks_anything(ttl):
                unchecked_rules.add(rule.rule_id)
        try:
            query_nodes[rule.rule_id] = _named_query_nodes(ttl)
        except Exception as e:  # noqa: BLE001 — rdflib's serializer raises a bare Exception
            warnings.append(
                f"rule {rule.name!r} ({rule.rule_id}) was not published: it could not be compiled ({type(e).__name__})"
            )
            load_failures.append(rule.rule_id)
            continue
        publishable.append(rule)

    conflicting = _conflicting_rules(query_nodes)
    for rule in publishable:
        if rule.rule_id in conflicting:
            warnings.append(
                f"rule {rule.name!r} ({rule.rule_id}) was not published: it defines the named SHACL node "
                f"{conflicting[rule.rule_id]} differently from another Active rule"
            )
    publishable = [r for r in publishable if r.rule_id not in conflicting]

    publishable = _drop_rules_that_break_the_merge(publishable, uri_prefix, warnings)
    if not publishable and load_failures:
        # Nothing loads: keep what is applied now rather than publishing empty
        # artifacts (when the loader itself is broken, every rule fails).
        raise RuleValidationError(
            "none of the Active rules could be loaded; nothing was published: " + "; ".join(warnings)
        )
    if not publishable and not confirm_empty:
        # Every Active rule was left out: publishing would clear what is applied.
        raise RulePublishEmptyError(
            "every Active rule was left out, so publishing would remove every rule currently applied to this "
            "namespace; " + "; ".join(warnings) + "; send confirmEmpty: true to confirm"
        )
    constraints_ttl, rules_ttl = _compile_artifacts(publishable, uri_prefix)
    _trial_load(constraints_ttl, advanced=False)
    _trial_load(rules_ttl, advanced=True)
    if not has_rule_constructs(rules_ttl):
        # Serve runs the rules artifact only when it holds a sh:sparql or sh:rule;
        # otherwise none of the cross-field rules in it is checked.
        for rule in publishable:
            if rule.kind == KIND_CROSS_FIELD:
                unchecked = _unchecked_cross_field(_compile_one(rule, uri_prefix))
                warnings.append(
                    f"rule {rule.name!r} ({rule.rule_id}): {', '.join(unchecked)} "
                    f"{'is' if len(unchecked) == 1 else 'are'} not checked on query results"
                )
                unchecked_rules.add(rule.rule_id)

    # Always (re)write both artifacts, INCLUDING when one is empty: a stale
    # non-empty artifact would keep enforcing rules the steward turned off.
    _write_artifacts(
        namespace,
        [
            (ONTOLOGY_ARTIFACT_SHACL, constraints_ttl or _EMPTY_RULES_ARTIFACT),
            (ONTOLOGY_ARTIFACT_SHACL_RULES, rules_ttl or _EMPTY_RULES_ARTIFACT),
        ],
        state,
    )

    n_rules = sum(1 for r in publishable if r.kind == KIND_CROSS_FIELD and r.rule_id not in unchecked_rules)
    n_constraints = sum(1 for r in publishable if r.kind != KIND_CROSS_FIELD and r.rule_id not in unchecked_rules)
    _log.info("rules_published", namespace=namespace, constraints=n_constraints, rules=n_rules, skipped=len(warnings))
    return n_constraints, n_rules, warnings


def _marked(ttl: str, rule: Rule) -> str:
    """``ttl`` with every shape marked as ``rule``'s, so a violation can be reported by the rule's name."""
    if not ttl.strip():
        return ""
    g = Graph().parse(data=ttl, format="turtle")
    annotate_rule_shapes(g, rule.rule_id, rule.name)
    return g.serialize(format="turtle")


def _compile_artifacts(rules: list[Rule], uri_prefix: str) -> tuple[str, str]:
    """The (constraints, rules) artifact Turtle for ``rules``, each rule's shapes marked with its id and name."""
    from coa_ontology.validation.shapes.config import compile_rules_to_shacl, compile_to_shacl

    constraint_parts: list[str] = []
    rule_parts: list[str] = []
    for rule in rules:
        config, custom_shapes, custom_rules = to_constraint_config([rule])
        try:
            constraint_parts.append(
                _marked(_merged_turtle([compile_to_shacl(config, uri_prefix), *custom_shapes]), rule)
            )
            rule_parts.append(
                _marked(_merged_turtle([compile_rules_to_shacl(config, uri_prefix), *custom_rules]), rule)
            )
        except Exception as e:  # noqa: BLE001 — ValueError from the compilers, a bare Exception from the serializer
            raise RuleValidationError(
                f"rule {clean_rule_name(rule.name)!r} could not be compiled: {str(e) or type(e).__name__}"
            ) from e
    try:
        return _merged_turtle(constraint_parts), _merged_turtle(rule_parts)
    except Exception as e:  # noqa: BLE001 — a bare Exception from the serializer
        raise RuleValidationError(f"the rules could not be compiled: {str(e) or type(e).__name__}") from e


def _artifacts_load(rules: list[Rule], uri_prefix: str) -> bool:
    try:
        constraints_ttl, rules_ttl = _compile_artifacts(rules, uri_prefix)
    except RuleValidationError:
        return False
    return (
        _trial_load_reason(constraints_ttl, advanced=False) is None
        and _trial_load_reason(rules_ttl, advanced=True) is None
    )


def _drop_rules_that_break_the_merge(rules: list[Rule], uri_prefix: str, warnings: list[str]) -> list[Rule]:
    """Leave out, and name, each rule that loads on its own but not merged with the others.

    For example two rules that give one named property shape different paths:
    each is valid, but the merged shape has two paths. The usual case (the merge
    loads) costs one trial load per artifact; otherwise rules are added one at a
    time and a rule whose addition breaks the load is left out.
    """
    if _artifacts_load(rules, uri_prefix):
        return rules
    kept: list[Rule] = []
    for rule in rules:
        if _artifacts_load([*kept, rule], uri_prefix):
            kept.append(rule)
        else:
            warnings.append(
                f"rule {rule.name!r} ({rule.rule_id}) was not published: merged with the other Active rules "
                "it is not valid SHACL (for example, it gives a shared named shape a different path)"
            )
    return kept


def _named_query_nodes(ttl: str) -> dict[URIRef, frozenset]:
    """The named (IRI) ``sh:sparql`` / ``sh:rule`` nodes in ``ttl``, each with its triples.

    Also serializes the rule on its own, so a rule the publish could not write
    fails here, where its name is known.
    """
    g = blank_node_safe_merge([ttl])
    g.serialize(format="turtle")
    nodes = {o for p in (_SH.sparql, _SH.rule) for o in g.objects(None, p) if isinstance(o, URIRef)}
    return {n: frozenset(g.predicate_objects(n)) for n in nodes}


def _conflicting_rules(query_nodes: dict[str, dict[URIRef, frozenset]]) -> dict[str, URIRef]:
    """Rule id -> the shared named node it defines differently from another rule.

    Merging two different definitions of one node gives it two queries, which
    the screen refuses, so neither rule can be published as written.
    """
    definitions: dict[URIRef, dict[frozenset, list[str]]] = {}
    for rule_id, nodes in query_nodes.items():
        for node, triples in nodes.items():
            definitions.setdefault(node, {}).setdefault(triples, []).append(rule_id)
    out: dict[str, URIRef] = {}
    for node, by_definition in definitions.items():
        if len(by_definition) > 1:
            for rule_ids in by_definition.values():
                for rule_id in rule_ids:
                    out.setdefault(rule_id, node)
    return out


def _validate_turtle_syntax(ttl: str | None) -> None:
    """Refuse unparseable Turtle, or Turtle outside the rule allowlist.

    Create, update and import store ``turtle`` verbatim and publish merges it
    into the served artifact, so the shared allowlist screen runs here (the same
    one serve applies at load): SHACL Core, plain ``sh:sparql`` constraints and
    ``sh:SPARQLRule`` (CONSTRUCT) / ``sh:TripleRule`` only; every embedded query
    parsed and its algebra checked; every pattern checked with RE2. Then the
    rule is loaded on its own (SHACL meta-shapes and a trial run), so a rule that
    would fail every Publish (``sh:minCount "one"``) is refused here. Raises
    ``RuleValidationError`` (HTTP 422) with the reason. Empty Turtle is valid.
    """
    if ttl is None or not ttl.strip():
        return
    try:
        screen_shapes_turtle(ttl)
    except ValueError as e:
        raise RuleValidationError(str(e)) from e
    # On its own, as Publish and serve will load it: the meta-shapes and a trial run.
    if reason := _trial_load_reason(ttl, advanced=True):
        raise RuleValidationError(f"the rule cannot be used: {reason}")


def _spec_regex(spec: object) -> str | None:
    """The ``params.regex`` of a spec-based pattern rule, if any."""
    params = spec.get("params") if isinstance(spec, dict) else None
    regex = params.get("regex") if isinstance(params, dict) else None
    return regex if isinstance(regex, str) else None


def _validate_spec_pattern(spec: dict[str, Any] | None) -> None:
    """Refuse a spec-based pattern rule whose regex RE2 cannot run (HTTP 422)."""
    regex = _spec_regex(spec)
    if regex is None:
        return
    if reason := check_pattern(regex):
        raise RuleValidationError(f"pattern {regex!r} cannot be used: {reason}")


def validate_spec_compiles(spec: dict[str, Any] | None, turtle: str | None, source: str = SOURCE_USER) -> None:
    """Refuse a spec that names an unknown rule type or can't compile (as update does).

    Only a spec the rule relies on is checked: Turtle, when present, is the
    rule's definition, and a rule with no spec is description-only.
    """
    if not spec or (turtle or "").strip():
        return
    probe = Rule(rule_id="", name="", kind=KIND_VALUE, source=source, status=STATUS_PENDING, spec=spec)
    if reason := _definition_problem(probe):
        raise RuleValidationError(f"the rule's logic can't be compiled: {reason}")


def validate_rule_content(turtle: str | None, spec: dict[str, Any] | None) -> None:
    """The write-boundary check for a rule's definition (Turtle and spec)."""
    _validate_turtle_syntax(turtle)
    _validate_spec_pattern(spec)
