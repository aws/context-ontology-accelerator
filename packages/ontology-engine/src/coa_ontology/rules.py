# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governance → Rules: FastAPI handlers for the standalone SHACL Rules store.

Mounted at ``/ontology/rules`` (see main.py). The api_proxy_handler maps the
public Smithy URIs (``/namespaces/{namespaceId}/rules...``) onto these routes.

CRUD + publish delegate to ``rules_store``. ``infer`` re-wires the existing LLM
constraint inferrer to the namespace ontology (not a proposal); ``import`` turns
an uploaded file into rule Rules. Both land results as PENDING_REVIEW.
"""

from __future__ import annotations

import base64
import csv
import io
import os
import uuid
from datetime import UTC, datetime
from threading import Thread
from typing import TYPE_CHECKING

import structlog
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from rdflib import RDF, BNode, Graph, Namespace
from rdflib.namespace import SH, NamespaceManager

from coa_ontology import dynamo_store
from coa_ontology import rules_store as cs

if TYPE_CHECKING:  # import only for type hints; runtime imports stay lazy
    from rdflib import Graph
    from rdflib.term import Node

_log = structlog.get_logger(__name__)

router = APIRouter()

# Async-job durability --------------------------------------------------
# Infer/import jobs are persisted in DynamoDB via dynamo_store.put/update/get_async_job
# (partition ``#ASYNCJOB#{kind}#``) so a running job survives a Fargate task
# recycle: the poll then returns the real status instead of 404.
# The shared stale-sweep retires a job whose worker died (task restarted) to
# ``failed`` on read, and count_active_async_jobs backs the in-flight 409 guard.
_INFER_KIND = "RULE_INFER"
_IMPORT_KIND = "RULE_IMPORT"

# INTERNAL statuses stored in DDB are lowercase to stay compatible with the shared
# sweep (dynamo_store.TERMINAL_JOB_STATUSES is lowercase: a job stored UPPERCASE
# would never match the terminal set and a completed job would be wrongly swept to
# failed after the stale window). The WIRE contract is normalized to the
# metric-service vocabulary (IN_PROGRESS/COMPLETED/FAILED) at the poll boundary so
# the Rules async UX lines up with the Metrics import UX.
_STATUS_PENDING = "pending"
_STATUS_RUNNING = "running"
_STATUS_COMPLETED = "completed"
_STATUS_FAILED = "failed"
_ACTIVE_STATUSES = (_STATUS_PENDING, _STATUS_RUNNING)

_WIRE_STATUS = {
    _STATUS_PENDING: "IN_PROGRESS",
    _STATUS_RUNNING: "IN_PROGRESS",
    _STATUS_COMPLETED: "COMPLETED",
    _STATUS_FAILED: "FAILED",
}


def _wire_status(internal: str) -> str:
    """Map an internal job status onto the metric-aligned wire vocabulary."""
    return _WIRE_STATUS.get(internal, "IN_PROGRESS")


def _safe_get_async_job(kind: str, job_id: str, namespace: str) -> dict | None:
    """Read the durable job record, tolerating an unreachable DynamoDB.

    Mirrors proposals._safe_get_async_job: a store error returns None so the
    caller raises a clean 404 rather than surfacing a 500 on the very poll the
    user relies on. The job PK is namespace-prefixed, so a foreign-namespace poll
    simply misses here and 404s — the same tenancy posture the proposal
    VALIDATE/INFER pollers already have (no separate 403 probe that would only
    leak a foreign job's existence).
    """
    try:
        return dynamo_store.get_async_job(kind, job_id, namespace=namespace)
    except Exception:  # noqa: BLE001 — fall through to 404 on any store error
        _log.warning("Failed to read %s job %s from DynamoDB", kind, job_id, exc_info=True)
        return None


# Dry-run jobs stay IN-MEMORY by design: a dry-run is a synchronous authoring-time
# preview, not a pollable async job
# that outlives its request, so it needs neither cross-restart durability nor the
# stale-sweep. Not a missed migration. Bounded by _evict_terminal to cap memory.
_dry_run_jobs: dict[str, dict] = {}
_MAX_DRY_RUN_JOBS = 200
# Upper bound on the single-sentence NL description accepted by POST
# /rules/draft. A rule description is one sentence; this caps an
# accidental whole-document paste so it 422s here rather than deep in the
# BedrockClient input guard. Generous to allow a short paragraph.
_MAX_RULE_DESCRIPTION_CHARS = 4000

# An updatedAt is an ISO-8601 timestamp; anything longer is not one.
_MAX_UPDATED_AT_CHARS = 64

# The 409 ``code`` for an edit made from an out-of-date copy of a rule.
RULE_CHANGED_CODE = "rule_changed"


def _rule_model_allowlist() -> frozenset[str]:
    """The set of Bedrock model ids a caller may request for rule drafting.

    ``modelId`` in the draft-rule body was passed to Bedrock verbatim, so a
    caller could invoke ANY model (cost / data-exfil / unapproved-model vector).
    We clamp it to an allowlist. When the deployment exposes an override set via
    ``BEDROCK_RULE_ALLOWED_MODELS`` (comma-separated), that set is honoured;
    otherwise ONLY the deployment default (``DEFAULT_RULE_MODEL_ID``) is allowed.
    The default is always implicitly a member — you can never deny the model the
    service itself falls back to.
    """
    from coa_common.bedrock import DEFAULT_RULE_MODEL_ID

    allowed = {DEFAULT_RULE_MODEL_ID}
    raw = os.getenv("BEDROCK_RULE_ALLOWED_MODELS") or ""
    allowed.update(m.strip() for m in raw.split(",") if m.strip())
    return frozenset(allowed)


def _resolve_rule_model_id(requested: str | None) -> str:
    """Clamp a caller-supplied ``modelId`` to the allowlist.

    - omitted / blank -> the deployment default (``DEFAULT_RULE_MODEL_ID``);
    - an allowlisted id -> used as-is;
    - a non-empty, NON-allowlisted id -> HTTP 400 (bad request): the request is
      well-formed but names a model the caller may not invoke. 400 (not 503)
      because this is a non-retryable CLIENT error — a 5xx would signal
      "service unavailable, retry me" and invite client retry storms for a
      request that will never succeed as sent.
    """
    from coa_common.bedrock import DEFAULT_RULE_MODEL_ID

    requested = (requested or "").strip()
    if not requested:
        return DEFAULT_RULE_MODEL_ID
    if requested in _rule_model_allowlist():
        return requested
    raise HTTPException(400, f"requested model {requested!r} is not allowed")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _evict_terminal(jobs: dict[str, dict], cap: int) -> None:
    """Cap an in-memory job dict, dropping the oldest terminal entries first.

    Only the dry-run flow uses this now — infer/import jobs are persisted in
    DynamoDB and bounded by their TTL/stale-sweep, not an in-process cap.
    """
    if len(jobs) <= cap:
        return
    terminal = [j for j in jobs.values() if j.get("status") in ("completed", "failed")]
    terminal.sort(key=lambda j: j.get("created_at", ""))
    for j in terminal[: len(jobs) - cap]:
        jobs.pop(j["job_id"], None)


# ── CRUD ────────────────────────────────────────────────────────────────

# Contract bounds for ListRules pagination (camelCase query params per the
# Smithy model). The store returns an in-memory list; maxResults caps the page
# and nextToken carries an OFFSET cursor over that stable-sorted list. Honoring
# the cursor (rather than silently truncating at the cap and returning a null
# nextToken) keeps the PaginatedOutput contract correct: an absent nextToken
# MUST mean "no more results", so when the list exceeds the cap we emit a
# cursor instead of dropping the tail.
LIST_RULES_DEFAULT_MAX_RESULTS = 200
LIST_RULES_MAX_RESULTS = 1000


def _encode_rules_cursor(offset: int) -> str:
    """Opaque, URL-safe cursor = base64 of the next offset into the sorted list."""
    return base64.urlsafe_b64encode(f"offset:{offset}".encode()).decode()


def _decode_rules_cursor(token: str | None) -> int:
    """Parse a nextToken back to a non-negative offset; reject malformed tokens.

    A bad cursor is a client error (stale/garbage token), not a silent reset to
    page 0 — that would re-serve the first page forever and hide data.
    """
    if not token:
        return 0

    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        prefix, _, val = raw.partition(":")
        if prefix != "offset":
            raise ValueError("unexpected cursor prefix")
        offset = int(val)
    except Exception as e:  # noqa: BLE001 — any parse failure is a bad-input 400
        raise HTTPException(400, "invalid nextToken") from e
    if offset < 0:
        raise HTTPException(400, "invalid nextToken")
    return offset


@router.get("")
def list_rules(
    namespace: str = "default",
    kind: str | None = Query(None),
    status: str | None = Query(None),
    max_results: int | None = Query(None, alias="maxResults", ge=1, le=LIST_RULES_MAX_RESULTS),
    next_token: str | None = Query(None, alias="nextToken"),
):
    """List the namespace's Rules, optionally filtered by kind and/or status.

    Query parameters use the contract's camelCase (``maxResults``, ``nextToken``);
    the API proxy forwards them verbatim, so a snake_case-only binding would
    silently drop them. ``nextToken`` is an opaque offset cursor over the
    stable-sorted store list: when more rules remain past the page, the response
    returns a cursor to fetch them; when the page reaches the end, nextToken is
    ``None`` (PaginatedOutput: absent token == no more results).
    """
    # Query(...) sentinels only resolve under the ASGI request cycle; when the
    # handler is called directly (tests, internal reuse) they arrive as Query
    # objects. Coerce anything that isn't a plain str back to None so filtering
    # is driven only by real caller input.
    kind = kind if isinstance(kind, str) else None
    status = status if isinstance(status, str) else None
    cap = max_results if isinstance(max_results, int) else LIST_RULES_DEFAULT_MAX_RESULTS
    offset = _decode_rules_cursor(next_token if isinstance(next_token, str) else None)
    rules = cs.list_rules(namespace, kind=kind, status=status)
    page = rules[offset : offset + cap]
    next_offset = offset + cap
    next_cursor = _encode_rules_cursor(next_offset) if next_offset < len(rules) else None
    out: dict = {"rules": [c.to_wire() for c in page], "nextToken": next_cursor}
    if offset == 0:
        # The first page also says what the published rule files hold.
        out.update(cs.published_rules_state(namespace))
    return out


# constraint_type values that need the SHACL-AF (rules) compile path. Anything
# else is a plain value constraint. Single source of truth for deriving the
# stored ``kind`` when the authoring UI doesn't send one (one-concept flow).
_RULE_CONSTRAINT_TYPES = frozenset({"temporal", "cross_field", "custom"})


def _kind_from_spec(spec: object) -> str:
    """Derive a Rule ``kind`` from a (generated) spec's constraint_type.

    The authoring UI collapsed value-vs-cross-field into a single "rule", so the
    create route no longer receives ``kind``. A temporal/cross_field/custom
    constraint_type routes through the rules compiler; everything else is a
    value rule. Defaults to ``value`` when there's no spec to read
    (e.g. a raw-Turtle-only create) — the safe, non-advisory default.
    """
    if isinstance(spec, dict):
        ctype = str(spec.get("constraint_type") or "").strip().lower()
        if ctype in _RULE_CONSTRAINT_TYPES:
            return cs.KIND_CROSS_FIELD
    return cs.KIND_VALUE


@router.post("", status_code=201)
def create_rule(body: dict, namespace: str = "default"):
    """Create a manually authored Rule (USER_ADDED, active by default)."""
    # The authoring UI shows ONE concept ("a rule"); the steward does not
    # pick constraint-vs-rule. When the body omits ``kind`` we derive
    # it from the (generated) spec's constraint_type so the stored Rule still
    # routes to the right compile path; this mirrors the inference used by
    # /infer and the Turtle import classifier.
    kind = body.get("kind") or _kind_from_spec(body.get("spec"))
    # A manual rule only: inferred and imported rules come from Infer and Import,
    # and need review, so this route never creates one (and never one Active).
    source = body.get("source")
    if source not in (None, cs.SOURCE_USER):
        raise HTTPException(
            422,
            f"source {source!r} can't be created here: inferred and imported rules come from Infer and Import "
            "and need review",
        )
    status = body.get("status")
    if status is not None and status not in (cs.STATUS_ACTIVE, cs.STATUS_DISABLED):
        raise HTTPException(422, f"status must be {cs.STATUS_ACTIVE!r} or {cs.STATUS_DISABLED!r}")
    try:
        rule = cs.create_rule(
            namespace,
            name=body["name"],
            kind=kind,
            class_uri=body.get("classUri"),
            property=body.get("property"),
            description=body.get("description", ""),
            spec=body.get("spec"),
            turtle=body.get("turtle"),
            status=status,
        )
    except cs.RuleConflictError as e:
        raise HTTPException(409, str(e)) from e
    except cs.RuleValidationError as e:
        raise HTTPException(422, str(e)) from e
    except KeyError as e:
        raise HTTPException(422, f"missing required field: {e}") from e
    return {"rule": rule.to_wire(), "warnings": []}


@router.post("/draft")
def draft_rule(body: dict, namespace: str = "default"):
    """Translate ONE plain-English rule description into draft SHACL (no persist).

    Powers the single-rule authoring form's "Generate" affordance: the steward
    types a description, this returns a DRAFT ``{spec, turtle, enforceable,
    warnings, modelId}`` that the UI drops into the editable Turtle box for
    review and edit before a separate ``POST`` saves it. Creates nothing and
    never auto-enables — the generation is advisory until the human saves it.

    The drafting model defaults to ``DEFAULT_RULE_MODEL_ID`` (Opus 5.5, settable
    deployment-wide via ``BEDROCK_RULE_MODEL_ID``) and can be overridden
    per-request with an optional ``modelId`` in the body.
    """
    from coa_ontology.validation.shapes.nl_generator import ontology_property_labels, translate_rule

    description = (body.get("description") or "").strip()
    if not description:
        raise HTTPException(422, "description is required to generate a rule")
    # A single authoring sentence is short; cap it so an accidental paste of a
    # whole document fails fast with a clear 422 here rather than deep in the
    # Bedrock client's 200k-char input guard.
    if len(description) > _MAX_RULE_DESCRIPTION_CHARS:
        raise HTTPException(
            422,
            f"description is too long ({len(description)} chars); "
            f"keep it under {_MAX_RULE_DESCRIPTION_CHARS} characters",
        )
    kind = body.get("kind") or cs.KIND_CROSS_FIELD
    if kind not in (cs.KIND_VALUE, cs.KIND_CROSS_FIELD):
        raise HTTPException(422, f"kind must be {cs.KIND_VALUE!r} or {cs.KIND_CROSS_FIELD!r}")
    model_id = _resolve_rule_model_id(body.get("modelId"))
    # The namespace ontology's properties, so fields named in words resolve to IRIs.
    # Only the target class's properties, so a word never resolves to another class's field.
    target = body.get("classUri") if isinstance(body.get("classUri"), str) else None
    properties: dict[str, str] | None = None
    try:
        ontology_turtle = cs.read_namespace_ontology_turtle(namespace)
        properties = ontology_property_labels(ontology_turtle, target) if ontology_turtle else None
    except Exception:  # noqa: BLE001 - grounding is an aid: draft without it
        _log.warning("rules_draft_ontology_unreadable", namespace=namespace, exc_info=True)
    try:
        draft = translate_rule(
            description,
            kind=kind,
            class_uri=body.get("classUri"),
            property_hint=body.get("property"),
            model_id=model_id,
            ontology_properties=properties,
        )
    except Exception as e:  # noqa: BLE001 — surface as 502 rather than a 500 stacktrace
        raise HTTPException(502, f"rule generation failed: {type(e).__name__}") from e
    # Echo the model that drafted the rule so the UI/review trail can show it.
    draft["modelId"] = model_id
    return draft


@router.get("/{rule_id}")
def get_rule(rule_id: str, namespace: str = "default"):
    """Fetch a single Rule by id."""
    try:
        return {"rule": cs.get_rule(namespace, rule_id).to_wire()}
    except cs.RuleNotFoundError as e:
        raise HTTPException(404, f"Rule '{rule_id}' not found") from e


@router.get("/{rule_id}/turtle")
def get_rule_turtle(rule_id: str, namespace: str = "default"):
    """Compile a single rule to its SHACL (Turtle) fragment, on demand.

    Lets the UI show an EDITABLE SHACL view of a spec-based rule (e.g. an
    inferred one) that has no materialized ``turtle`` yet. Returns the rule's
    stored turtle verbatim when it already has one. Uses the same compilers as
    publish, so the Turtle shown is exactly what would be enforced.
    """
    try:
        rule = cs.get_rule(namespace, rule_id)
    except cs.RuleNotFoundError as e:
        raise HTTPException(404, f"Rule '{rule_id}' not found") from e
    try:
        turtle = cs.compile_rule_to_turtle(namespace, rule)
    except cs.RuleValidationError as e:
        # No ontology to compile against, or an under-specified spec: 422 so the
        # UI can fall back (e.g. let the user author from scratch) with a reason.
        raise HTTPException(422, str(e)) from e
    return {"turtle": turtle}


@router.put("/{rule_id}")
def update_rule(rule_id: str, body: dict, namespace: str = "default"):
    """Patch a Rule; passing ``status`` active/disabled is how a review resolves.

    An optional ``expectedUpdatedAt`` (the ``updatedAt`` the client loaded) makes
    the edit fail with 409 when someone else changed the rule in the meantime.
    """
    expected = body.get("expectedUpdatedAt")
    if expected is not None and (not isinstance(expected, str) or len(expected) > _MAX_UPDATED_AT_CHARS):
        raise HTTPException(422, "expectedUpdatedAt must be the rule's updatedAt value")
    try:
        rule = cs.update_rule(
            namespace,
            rule_id,
            expected_updated_at=expected,
            name=body.get("name"),
            status=body.get("status"),
            class_uri=body.get("classUri"),
            property=body.get("property"),
            description=body.get("description"),
            spec=(
                # Explicit JSON null = drop the stored spec (edited Turtle now
                # supersedes it); key absent = leave spec unchanged.
                cs._CLEAR if ("spec" in body and body["spec"] is None) else body.get("spec")
            ),
            turtle=body.get("turtle"),
        )
    except cs.RuleNotFoundError as e:
        raise HTTPException(404, f"Rule '{rule_id}' not found") from e
    except cs.RuleStaleError as e:
        # A coded 409, so the client can tell it from a name clash and reload the rule.
        # X-Amzn-ErrorType names the modelled shape, so a restJson1 client raises ConflictError, not "rule_changed".
        return JSONResponse(
            status_code=409,
            content={"detail": str(e), "code": RULE_CHANGED_CODE},
            headers={"X-Amzn-ErrorType": "ConflictError"},
        )
    except cs.RuleConflictError as e:
        raise HTTPException(409, str(e)) from e
    except cs.RuleValidationError as e:
        raise HTTPException(422, str(e)) from e
    return {"rule": rule.to_wire(), "warnings": []}


@router.delete("/{rule_id}", status_code=204)
def delete_rule(rule_id: str, namespace: str = "default"):
    """Delete a Rule by id."""
    try:
        cs.delete_rule(namespace, rule_id)
    except cs.RuleNotFoundError as e:
        raise HTTPException(404, f"Rule '{rule_id}' not found") from e


# ── Publish ──────────────────────────────────────────────────────────────


@router.post("/publish")
def publish_rules(body: dict | None = None, namespace: str = "default"):
    """Compile the namespace's ACTIVE Rules and publish the two SHACL artifacts.

    A publish that leaves no rule applied (no Active rule, or every Active rule
    left out at compile) needs ``confirmEmpty: true``; otherwise it is a 422
    with ``code: "confirm_empty_required"`` and nothing is written.
    """
    confirm_empty = isinstance(body, dict) and body.get("confirmEmpty") is True
    try:
        n_constraints, n_rules, warnings = cs.compile_and_publish(namespace, confirm_empty=confirm_empty)
    except cs.RulePublishEmptyError as e:
        # A coded 422, so a client can ask the steward to confirm without reading the message.
        return JSONResponse(status_code=422, content={"detail": str(e), "code": cs.CONFIRM_EMPTY_CODE})
    except cs.RuleValidationError as e:
        raise HTTPException(422, str(e)) from e
    except cs.RulePublishConflictError as e:
        raise HTTPException(409, str(e)) from e
    except cs.RulePublishError as e:
        raise HTTPException(503, str(e)) from e
    return {
        "constraintsPublished": n_constraints,
        "rulesPublished": n_rules,
        "warnings": warnings,
    }


# ── Inference (namespace-level, standalone) ───────────────────────────────


def _infer_warnings(inferred_count: int, class_count: int, skipped_props: int) -> list[str]:
    """Human-readable advisories for an inference run.

    Parity with ``_import_warnings``: a zero- or partial-result inference must
    explain itself rather than surfacing a bare "0 added". Shared by the
    (currently single) worker so the message set lives in one place and is
    unit-testable without running the LLM.
    """
    warnings: list[str] = []
    if inferred_count == 0:
        if class_count == 0:
            warnings.append(
                "No classes were found in the published ontology, so there was "
                "nothing to infer rules from. Publish an ontology with classes "
                "and properties, or import rules from a file instead."
            )
        else:
            warnings.append(
                "No rules could be inferred from the ontology schema — "
                "its properties carry no datatype, cardinality or range "
                "information to turn into rules. Author rules directly or "
                "import them from a file instead."
            )
    if skipped_props:
        warnings.append(
            f"{skipped_props} property/properties were skipped — the inference "
            "step could not derive a usable rule for them."
        )
    return warnings


def _run_infer_rules(job_id: str, namespace: str) -> None:
    """Background worker: infer Rules from the namespace ontology.

    Stores results as LLM_INFERRED / PENDING_REVIEW. Reuses
    infer_constraints_from_ontology with the published namespace ontology TTL
    (not a proposal's ontology_turtle). Status transitions are persisted to
    DynamoDB (update_async_job) so a poll on another task — or after this task is
    recycled — observes real progress instead of a vanished in-memory entry.
    """
    from coa_ontology.validation.shapes.nl_generator import infer_constraints_from_ontology

    dynamo_store.update_async_job(_INFER_KIND, job_id, {"status": _STATUS_RUNNING}, namespace=namespace)
    try:
        turtle = cs.read_namespace_ontology_turtle(namespace)
        if not turtle:
            dynamo_store.update_async_job(
                _INFER_KIND,
                job_id,
                {"status": _STATUS_FAILED, "error": "namespace has no published ontology to infer from"},
                namespace=namespace,
            )
            return
        inferred = infer_constraints_from_ontology(turtle)
        # Flatten the inferred ConstraintConfig into pending-review Rules.
        to_add: list[cs.Rule] = []
        skipped_props = 0
        for cc in inferred.classes:
            for pc in cc.constraints:
                spec = pc.model_dump()
                # A constraint the generator produced but left empty (no usable
                # property name) can't become an enforceable rule — count it as
                # skipped so the user learns the run was partial, rather than
                # dropping it silently.
                if not pc.property_name:
                    skipped_props += 1
                    continue
                kind = (
                    cs.KIND_CROSS_FIELD
                    if str(getattr(pc.constraint_type, "value", pc.constraint_type))
                    in (
                        "temporal",
                        "cross_field",
                        "custom",
                    )
                    else cs.KIND_VALUE
                )
                to_add.append(
                    cs.Rule(
                        rule_id=str(uuid.uuid4()),
                        name=f"{cc.class_name}.{pc.property_name} ({pc.constraint_type})",
                        kind=kind,
                        source=cs.SOURCE_INFERRED,
                        status=cs.STATUS_PENDING,
                        class_uri=cc.class_uri,
                        property=pc.property_name,
                        description=pc.description,
                        spec=spec,
                        created_at=_now(),
                        updated_at=_now(),
                    )
                )
        added = cs.add_rules(namespace, to_add)
        warnings = _infer_warnings(added, len(inferred.classes), skipped_props)
        # ``total``/``processed`` carry the metric-aligned progress counters: infer
        # is a single opaque pass, so they jump 0 -> candidate-count on completion
        # (coarse until chunking lands) and the UI renders the same fraction the
        # Metrics import UX does.
        total = len(to_add)
        dynamo_store.update_async_job(
            _INFER_KIND,
            job_id,
            {
                "status": _STATUS_COMPLETED,
                "inferredCount": added,
                "processed": total,
                "total": total,
                "warnings": warnings,
            },
            namespace=namespace,
        )
    except Exception as e:  # noqa: BLE001
        _log.error("infer rules failed for job %s: %s", job_id, e, exc_info=True)
        dynamo_store.update_async_job(
            _INFER_KIND,
            job_id,
            {
                "status": _STATUS_FAILED,
                "error": f"Rule inference failed: {type(e).__name__}",
                "errors": [f"Rule inference failed: {type(e).__name__}"],
            },
            namespace=namespace,
        )


@router.post("/infer", status_code=202)
def infer_rules(namespace: str = "default"):
    """Kick off async LLM inference of Rules from the namespace ontology."""
    resolved = cs.resolve_namespace_ontology(namespace)
    if not resolved:
        raise HTTPException(404, f"namespace '{namespace}' has no registered ontology")
    # A second infer for the SAME namespace while one is still in flight is
    # wasted LLM spend and races two writers into the same store. Reject it with
    # 409 Conflict (the existing job keeps running; the caller polls it). "In
    # flight" = a non-terminal job already recorded for this namespace. The count
    # is a durable scan (count_active_async_jobs) so the guard survives a task
    # recycle — the in-memory ``.values()`` scan it replaced reset to empty on
    # restart, silently allowing a duplicate run.
    if dynamo_store.count_active_async_jobs(_INFER_KIND, namespace) > 0:
        raise HTTPException(409, f"an inference job is already running for namespace '{namespace}'")
    job_id = str(uuid.uuid4())
    # Record the owning namespace on the job so the poll route can verify a
    # caller only reads jobs for its own namespace (tenancy guard).
    dynamo_store.put_async_job(
        _INFER_KIND,
        job_id,
        {"job_id": job_id, "status": _STATUS_PENDING, "inferredCount": 0, "processed": 0, "total": 0},
        namespace=namespace,
    )
    Thread(target=_run_infer_rules, args=(job_id, namespace), daemon=True).start()
    return {"jobId": job_id, "status": _wire_status(_STATUS_PENDING)}


@router.get("/infer/jobs/{job_id}")
def get_infer_rules_job(job_id: str, namespace: str = "default"):
    """Poll the status of an inference job."""
    job = _safe_get_async_job(_INFER_KIND, job_id, namespace)
    # A job's PK is namespace-prefixed, so a caller scoped to another namespace
    # simply misses here and gets a 404 — the same tenancy posture the proposal
    # VALIDATE/INFER pollers use.
    if not job:
        raise HTTPException(404, f"infer job '{job_id}' not found")
    return {
        "jobId": job_id,
        "status": _wire_status(str(job.get("status", _STATUS_PENDING))),
        "error": job.get("error"),
        "errors": job.get("errors", []),
        "inferredCount": job.get("inferredCount"),
        "processed": job.get("processed", 0),
        "total": job.get("total", 0),
        "warnings": job.get("warnings", []),
    }


# ── Dry-run: validate a Rule against sampled data (authoring-time) ─────────
# Non-destructive preview — never mutates Rule status or published artifacts.
# See rules_dry_run.py.

# Default sample cap (instances/triples pulled from the KG to validate against).
# Mirrors the serve query-time Tier-3 CONSTRUCT bound so the preview behaves like
# production; a caller may lower it via sampleLimit (Smithy @range 1..5000).
_DEFAULT_DRY_RUN_SAMPLE = 500


@router.post("/dry-run", status_code=202)
def dry_run_rules(body: dict | None = None, namespace: str = "default"):
    """Kick off an async dry-run of one Rule (``ruleId``) or all PENDING_REVIEW.

    Non-destructive: validates the Rule(s) against a bounded data sample without
    publishing or enabling them. Returns a job handle to poll.
    """
    from coa_ontology import rules_dry_run as dr

    body = body or {}
    rule_id = body.get("ruleId")
    sample_limit = body.get("sampleLimit") or _DEFAULT_DRY_RUN_SAMPLE

    resolved = cs.resolve_namespace_ontology(namespace)
    if not resolved:
        raise HTTPException(404, f"namespace '{namespace}' has no registered ontology")

    job_id = str(uuid.uuid4())
    _evict_terminal(_dry_run_jobs, _MAX_DRY_RUN_JOBS)
    # Record the owning namespace so the poll route enforces the same per-tenant
    # boundary as infer/import: a caller may only read its own namespace's job.
    _dry_run_jobs[job_id] = {
        "job_id": job_id,
        "namespace": namespace,
        "status": "pending",
        "created_at": _now(),
        "results": [],
    }
    Thread(
        target=dr.run_dry_run_job,
        args=(_dry_run_jobs, job_id, namespace, rule_id, sample_limit, dr.default_graph_client_factory),
        daemon=True,
    ).start()
    return {"jobId": job_id, "status": "pending"}


@router.get("/dry-run/jobs/{job_id}")
def get_dry_run_rules_job(job_id: str, namespace: str = "default"):
    """Poll a dry-run job.

    Non-destructive; ``results`` carries the four-state per-Rule outcome
    (conforms | violations | not_evaluable | error).
    """
    job = _dry_run_jobs.get(job_id)
    if not job:
        raise HTTPException(404, f"dry-run job '{job_id}' not found")
    # Cross-namespace read 404s (not 403) for leak-free tenancy symmetry with the
    # infer/import pollers: a 403 here would confirm a foreign job EXISTS (an
    # existence oracle), whereas a 404 reveals nothing. Dry-run jobs live in a
    # process-global in-memory dict (not a namespace-prefixed DDB key), so the
    # namespace must be matched explicitly here rather than falling out of a keyspace miss.
    if job.get("namespace") is not None and job["namespace"] != namespace:
        raise HTTPException(404, f"dry-run job '{job_id}' not found")
    return {
        "jobId": job_id,
        "status": job["status"],
        "error": job.get("error"),
        "results": job.get("results", []),
        "warnings": job.get("warnings", []),
    }


# ── File import → auto-generate rules for review ──────────────────────────

_IMPORT_PREFIX = "rules-import"

# Import GetObject's a caller-named S3 object. Without a size cap a caller
# can point the importer at an arbitrarily large object and exhaust the task's
# memory (the whole body is read() into RAM, then parsed by rdflib/csv). We
# head_object FIRST and refuse anything over this bound with HTTP 413. A few MB
# comfortably covers any legitimate CSV/Turtle/policy upload.
_MAX_IMPORT_BYTES = 5 * 1024 * 1024


def _s3_error_code(exc: Exception) -> str | None:
    """Best-effort extraction of an AWS error code from a botocore ClientError.

    Returns the ``Error.Code`` string (e.g. ``"NoSuchKey"``, ``"404"``) when the
    exception looks like a botocore ClientError, else ``None``. Kept defensive so
    a non-boto fake in tests (which raises a plain exception) simply yields None.
    """
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        code = resp.get("Error", {}).get("Code")
        if code:
            return str(code)
    return None


def _assert_import_object_within_cap(s3_key: str) -> None:
    """head_object the import target and enforce the size + existence contract.

    - object missing (NoSuchKey / 404 / NoSuchBucket) -> HTTP 404;
    - object larger than ``_MAX_IMPORT_BYTES`` -> HTTP 413;
    - any other S3/transport failure -> HTTP 502 (upstream dependency failed).

    Runs BEFORE GetObject so an oversize body is never pulled into memory.
    """
    try:
        head = dynamo_store._get_s3().head_object(Bucket=dynamo_store._S3_BUCKET, Key=s3_key)
    except Exception as e:  # noqa: BLE001 — classify by S3 error code below
        code = _s3_error_code(e)
        if code in ("NoSuchKey", "NoSuchBucket", "404", "NotFound"):
            raise HTTPException(404, f"uploaded file not found at '{s3_key}'") from e
        # An unexpected S3/transport error is an upstream dependency failure, not
        # a client error — surface it as 502 rather than masquerading as a 404.
        raise HTTPException(502, f"could not stat uploaded file: {type(e).__name__}") from e
    size = head.get("ContentLength")
    if isinstance(size, int) and size > _MAX_IMPORT_BYTES:
        raise HTTPException(
            413,
            f"uploaded file is too large ({size} bytes); the import limit is {_MAX_IMPORT_BYTES} bytes",
        )


def _assert_import_key_in_namespace(s3_key: str, namespace: str) -> None:
    """Reject an import s3Key that does not belong to ``namespace``.

    ``import_rules`` GetObjects a caller-supplied key. Without this guard a
    caller scoped to namespace A could read any object in the bucket (including
    another tenant's import under ``rules-import/<other-ns>/...``) by passing a
    foreign key. The upload-url route mints keys as
    ``rules-import/<namespace>/<uuid>/<filename>`` (see get_rule_upload_url),
    so the key is well-formed ONLY when it sits under this namespace's prefix.
    We also reject any ``..`` segment so a crafted key cannot climb out of the
    prefix. A mismatch is a 403 (authorization failure), not a 404.
    """
    expected_prefix = f"{_IMPORT_PREFIX}/{namespace}/"
    if ".." in s3_key.split("/") or not s3_key.startswith(expected_prefix):
        raise HTTPException(403, "s3Key does not belong to this namespace")


@router.post("/import/upload-url")
def get_rule_upload_url(body: dict, namespace: str = "default"):
    """Mint a presigned S3 PUT URL for uploading an import file."""
    filename = body.get("filename")
    if not filename:
        raise HTTPException(422, "filename is required")
    s3_key = f"{_IMPORT_PREFIX}/{namespace}/{uuid.uuid4().hex}/{filename}"
    s3 = dynamo_store._get_s3()
    url = s3.generate_presigned_url(
        "put_object",
        Params={"Bucket": dynamo_store._S3_BUCKET, "Key": s3_key},
        ExpiresIn=900,
    )
    return {"uploadUrl": url, "s3Key": s3_key}


def _rules_from_csv(raw: bytes) -> list[cs.Rule]:
    """CSV (name, class_uri, property, description) -> one rule Rule per row.

    Deterministic, LLM-free on-ramp for users without SHACL knowledge. CSV cannot
    express sh:sparql rules or multi-constraint shapes, so every row is a rule.
    """
    rules: list[cs.Rule] = []
    text = raw.decode("utf-8", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        name = (row.get("name") or "").strip()
        if not name:
            continue
        rules.append(
            cs.Rule(
                rule_id=str(uuid.uuid4()),
                name=name,
                kind=cs.KIND_CROSS_FIELD,
                source=cs.SOURCE_IMPORTED,
                status=cs.STATUS_PENDING,
                class_uri=(row.get("class_uri") or "").strip() or None,
                property=(row.get("property") or "").strip() or None,
                description=(row.get("description") or "").strip(),
                created_at=_now(),
                updated_at=_now(),
            )
        )
    return rules


def _classify_shacl_shape(graph: Graph, shape: Node) -> str:
    """Classify one SHACL shape as a constraint or a rule by its geometry.

    Constraint = a NodeShape whose only quality assertions are sh:property /
    datatype / cardinality (per-field validation). Rule = a shape carrying a
    SPARQL-based rule (sh:sparql, sh:rule, sh:SPARQLConstraint, sh:construct) —
    i.e. a cross-field / cross-row condition. When a shape has both, the SPARQL
    presence wins (it's the stronger signal), matching how the two compilers in
    rules_store split work. Lossless: the raw turtle for the shape is preserved.
    """
    SH = Namespace("http://www.w3.org/ns/shacl#")
    sparql_markers = (SH.sparql, SH.rule, SH.SPARQLConstraint, SH.construct, SH.select, SH.jsFunctionName)
    for p in sparql_markers:
        if (shape, p, None) in graph:
            return cs.KIND_CROSS_FIELD
    # Also treat a shape that only targets a class with a SPARQL-based rule node
    # referenced elsewhere as a rule; otherwise it's a plain constraint shape.
    return cs.KIND_VALUE


def _rules_from_ttl(raw: bytes) -> list[cs.Rule]:
    """Parse an uploaded Turtle file and split its shapes into pending Rules.

    One Rule per top-level SHACL shape (sh:NodeShape or any subject with a
    sh:targetClass / sh:property / SPARQL marker). Each Rule is classified
    constraint-vs-rule by :func:`_classify_shacl_shape` and carries the raw
    turtle for that shape (round-tripped through rdflib so the compiler ingests
    exactly one well-formed shape). A single file may therefore yield BOTH
    constraints and rules — they are separated automatically here, not by the
    user, and all land PENDING_REVIEW.
    """
    SH = Namespace("http://www.w3.org/ns/shacl#")
    g = Graph()
    # rdflib raises BadSyntax on malformed turtle. Its str() is often empty,
    # which breaks structlog's rich renderer in the outer handler, so convert it
    # here into an HTTPException carrying a real message (-> clean 422).
    try:
        g.parse(data=raw.decode("utf-8", errors="replace"), format="turtle")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — any parse failure is a bad-input 422
        detail = str(e).strip() or f"invalid Turtle ({type(e).__name__})"
        raise HTTPException(422, f"could not parse uploaded Turtle: {detail}") from e

    # Shape subjects: explicit NodeShape/PropertyShape, or anything asserting a
    # sh:targetClass / sh:property / SPARQL marker (covers un-typed shapes).
    shape_subjects: set = set()
    for s in g.subjects(RDF.type, SH.NodeShape):
        shape_subjects.add(s)
    for marker in (SH.targetClass, SH.property, SH.sparql, SH.rule):
        for s, _, _ in g.triples((None, marker, None)):
            shape_subjects.add(s)

    rules: list[cs.Rule] = []
    for shape in sorted(shape_subjects, key=str):
        kind = _classify_shacl_shape(g, shape)
        # Serialize just this shape's triples into a standalone turtle snippet so
        # the per-rule compiler gets one well-formed shape with shared prefixes.
        sub = Graph()
        sub.namespace_manager = NamespaceManager(sub)
        for prefix, ns in g.namespaces():
            sub.bind(prefix, ns)
        _copy_shape_triples(g, sub, shape)
        shape_ttl = sub.serialize(format="turtle")

        target = next(g.objects(shape, SH.targetClass), None)
        name = str(shape).rsplit("#", 1)[-1].rsplit("/", 1)[-1] or f"imported-{len(rules) + 1}"
        rules.append(
            cs.Rule(
                rule_id=str(uuid.uuid4()),
                name=name,
                kind=kind,
                source=cs.SOURCE_IMPORTED,
                status=cs.STATUS_PENDING,
                class_uri=str(target) if target else None,
                description=(
                    "Imported cross-field rule from uploaded Turtle."
                    if kind == cs.KIND_CROSS_FIELD
                    else "Imported value rule from uploaded Turtle."
                ),
                turtle=shape_ttl,
                created_at=_now(),
                updated_at=_now(),
            )
        )
    return rules


def _copy_shape_triples(src: Graph, dst: Graph, shape: Node, _seen: set | None = None) -> None:
    """Copy a shape's triples into a sub-graph, following its structural closure.

    Follows blank-node objects (the common pyshacl idiom) AND named (IRI) objects
    reached through SHACL *structural* predicates — ``sh:property``, ``sh:node``,
    ``sh:qualifiedValueShape``, ``sh:not``/``sh:and``/``sh:or``/``sh:xone`` and the
    RDF list spine (``rdf:first``/``rdf:rest``). Without the IRI follow a
    shape that references another shape *by IRI* (e.g. ``sh:node ex:AddressShape``)
    would be copied with a dangling reference and the referenced shape's triples
    silently dropped — the imported rule then validates against an empty shape.

    IRI following is deliberately SCOPED to these predicates: blindly following
    every IRI object would drag in domain classes via ``rdf:type``/``sh:targetClass``
    and could walk the whole graph. ``_seen`` guards against cycles.
    """
    # SHACL predicates whose object is itself shape structure worth inlining.
    _SHAPE_REF_PREDS = {
        SH.property,
        SH.node,
        SH.qualifiedValueShape,
        getattr(SH, "not"),
        SH["and"],
        SH["or"],
        SH.xone,
        RDF.first,
        RDF.rest,
    }

    seen = _seen if _seen is not None else set()
    if shape in seen:
        return
    seen.add(shape)
    for p, o in src.predicate_objects(shape):
        dst.add((shape, p, o))
        if isinstance(o, BNode) or p in _SHAPE_REF_PREDS:
            _copy_shape_triples(src, dst, o, seen)


# How much of a document's text the rule extractor reads.
DOCUMENT_TEXT_LIMIT = 60_000


def _truncation_note(text: str) -> str | None:
    """The import warning for a document longer than the extractor reads, or None."""
    if len(text) <= DOCUMENT_TEXT_LIMIT:
        return None
    return (
        f"the document is {len(text):,} characters long; only the first {DOCUMENT_TEXT_LIMIT:,} were read, "
        "so rules stated after that point were not imported"
    )


# The import warning for a document with no readable text (a scanned PDF).
NO_TEXT_NOTE = (
    "No text could be read from this document. A scanned PDF has no text layer; "
    "export it with text, or paste the text into a .txt or .md file."
)

# The import warning for document rules whose definition could not be generated:
# the model call failed, or the model's reply held no usable rule.
GENERATION_FAILED_NOTE = (
    "{count} rule(s) were imported without a rule definition because one could not be generated; "
    "open each rule and generate or write its definition."
)
# translate_rule warning codes that mean no definition was drafted.
_NO_DEFINITION_CODES = frozenset({"generation_failed", "no_usable_output"})


def _rules_from_document(raw: bytes, filename: str, notes: list[str] | None = None) -> list[cs.Rule]:
    """LLM-extract governance rules stated in prose (PDF / Markdown / text).

    This is NOT the same as ``infer`` — infer reads the namespace ONTOLOGY schema
    and suggests structural constraints. This reads a CUSTOMER-SUPPLIED document
    that *states the rules in words* (policy PDF, requirements doc) and extracts
    them into candidate Rules. Results land PENDING_REVIEW for human approval.
    """
    from coa_common.bedrock import BedrockClient

    from coa_ontology.validation.shapes.nl_generator import translate_rule

    text = _extract_document_text(raw, filename)
    if not text.strip():
        # Nothing for the extractor to read: say why, rather than a bare "no rules".
        if notes is not None:
            notes.append(NO_TEXT_NOTE)
        return []
    if notes is not None and (note := _truncation_note(text)):
        notes.append(note)
    system = (
        "You extract data-governance rules from a document. Return STRICT JSON "
        "with a single top-level key: "
        '{"rules":[{"name":str,"kind":"value"|"cross_field","classUri":str|null,'
        '"property":str|null,"description":str}]}. A value rule validates one '
        "property on one class; a cross_field rule validates a relationship across "
        "fields or rows. Only extract rules the document explicitly states. No prose."
    )
    region = os.getenv("BEDROCK_REGION") or os.getenv("LLM_REGION") or os.getenv("AWS_REGION") or "us-east-1"
    client = BedrockClient(region=region)
    # BedrockInvocationResult.result is the parsed JSON (dict | list). We asked
    # for a dict with a "rules" array; tolerate a bare list defensively.
    result = client.invoke(system, text[:DOCUMENT_TEXT_LIMIT], max_tokens=4096)
    payload = result.result
    extracted = payload.get("rules", []) if isinstance(payload, dict) else (payload or [])

    rules: list[cs.Rule] = []
    failed_drafts = 0
    for item in extracted:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        kind = cs.KIND_CROSS_FIELD if _is_cross_field_kind(item.get("kind")) else cs.KIND_VALUE
        class_uri = str(item.get("classUri")).strip() if item.get("classUri") else None
        prop = str(item.get("property")).strip() if item.get("property") else None
        desc = str(item.get("description") or "").strip()
        # Generate a DRAFT SHACL body from the extracted description so the
        # pending rule is review-and-edit, not author-from-scratch. Best-effort:
        # a failure here must not drop the extracted rule — it just lands without
        # a body (same as the pre-generation behavior).
        spec = None
        turtle = None
        if desc:
            try:
                draft = translate_rule(desc, kind=kind, class_uri=class_uri, property_hint=prop)
                spec = draft.get("spec")
                turtle = draft.get("turtle")
                # translate_rule reports a failed model call or an unusable reply as
                # a warning, not an exception; without this the job says COMPLETED
                # with no warnings.
                warnings = draft.get("warnings") or []
                if (not spec and not turtle) or any(w.get("code") in _NO_DEFINITION_CODES for w in warnings):
                    failed_drafts += 1
            except Exception:  # noqa: BLE001 — body generation is best-effort
                failed_drafts += 1
                _log.warning(
                    "import: draft-rule generation failed for %r; keeping description-only", name, exc_info=True
                )
        rules.append(
            cs.Rule(
                rule_id=str(uuid.uuid4()),
                name=name,
                kind=kind,
                source=cs.SOURCE_IMPORTED,
                status=cs.STATUS_PENDING,
                class_uri=class_uri,
                property=prop,
                description=desc,
                spec=spec or {},
                turtle=turtle,
                created_at=_now(),
                updated_at=_now(),
            )
        )
    if failed_drafts and notes is not None:
        notes.append(GENERATION_FAILED_NOTE.format(count=failed_drafts))
    return rules


# The LLM is asked for "value" | "cross_field", but a model can still answer with
# the pre-rename word ("rule") or a hyphenated form. Treat all of them as
# cross-field so an extracted cross-field rule never compiles as a value rule.
_CROSS_FIELD_KIND_ALIASES = frozenset({"cross_field", "cross-field", "crossfield", "rule"})


def _is_cross_field_kind(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower() in _CROSS_FIELD_KIND_ALIASES


def _extract_document_text(raw: bytes, filename: str) -> str:
    """Best-effort text extraction for the LLM import path.

    Markdown / text decode directly. PDF uses pypdf when available; if it is not
    installed the import fails with a clear message rather than feeding bytes to
    the model.
    """
    lower = filename.lower()
    if lower.endswith(".pdf"):
        try:
            from pypdf import PdfReader
        except ImportError as e:  # pragma: no cover - env-dependent
            raise HTTPException(422, "PDF import requires the pypdf dependency") from e
        reader = PdfReader(io.BytesIO(raw))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    return raw.decode("utf-8", errors="replace")


_IMPORT_EXTS = (".csv", ".ttl", ".turtle", ".pdf", ".md", ".markdown", ".txt")


def _assert_importable_extension(name: str) -> None:
    """422 for a file whose extension the importers do not read; a name with none is read as CSV."""
    name = name.rsplit("/", 1)[-1].lower()
    if "." in name and not name.endswith(_IMPORT_EXTS):
        ext = name.rsplit(".", 1)[-1]
        raise HTTPException(
            422,
            f"this file type (.{ext}) can't be imported; use a rules file (.ttl), a spreadsheet (.csv), "
            "or a document (.md, .txt or .pdf)",
        )


def _generate_rules_from_file(namespace: str, raw: bytes, s3_key: str, notes: list[str] | None = None) -> list[cs.Rule]:
    """Dispatch an uploaded file to the right importer by extension.

    - .csv            -> deterministic CSV rows (rules)
    - .ttl / .turtle  -> SHACL shapes, auto-split into constraints AND rules
    - .pdf/.md/.txt   -> LLM extraction of rules stated in prose

    All produce SOURCE_IMPORTED / PENDING_REVIEW Rules behind one return shape.
    """
    name = s3_key.rsplit("/", 1)[-1].lower()
    if name.endswith(".csv"):
        return _rules_from_csv(raw)
    if name.endswith((".ttl", ".turtle")):
        return _rules_from_ttl(raw)
    if name.endswith((".pdf", ".md", ".markdown", ".txt")):
        return _rules_from_document(raw, name, notes)
    # Another extension (a .docx, a spreadsheet binary): refuse it with the reason
    # rather than parse it as CSV. A name with no extension is still read as CSV
    # (earlier callers sent text/csv under any name).
    _assert_importable_extension(name)
    return _rules_from_csv(raw)


# File extensions whose rule-generation is a fast, deterministic parse and can
# safely run inline within the API Gateway integration timeout (~29s). Document
# formats are NOT here: they call an LLM to extract plain-language rules, which
# for a multi-page policy exceeds the gateway timeout → 504. Those run async.
_SYNC_IMPORT_EXTS = (".csv", ".ttl", ".turtle")


def _is_sync_import(s3_key: str) -> bool:
    """True when the uploaded file's rule-generation is a fast deterministic parse.

    CSV/Turtle parse locally in milliseconds → safe to run synchronously and
    return the result (and importedCount) directly. Documents (.pdf/.md/.txt)
    invoke an LLM extractor that can exceed the API Gateway integration timeout,
    so they are dispatched to a background thread (mirrors the /infer flow) and
    the caller polls GET /import/jobs/{id}.
    """
    return s3_key.rsplit("/", 1)[-1].lower().endswith(_SYNC_IMPORT_EXTS)


def _do_import(namespace: str, raw: bytes, s3_key: str) -> tuple[int, int, int, list[str]]:
    """Generate rules from the uploaded bytes and reconcile them into Rules.

    Returns (added_pending, skipped_unchanged, changed, notes), where notes are
    extra import warnings (a document cut at DOCUMENT_TEXT_LIMIT). Raises HTTPException with
    a clean detail for caller-facing parse/validation errors (preserved verbatim).

    All or nothing: every generated rule is syntax-validated BEFORE any
    write. ``reconcile_imported_rules`` persists the whole batch in a single
    ``_save``; by validating the turtle of every rule up front we guarantee that
    a single bad rule aborts the import with HTTP 422 and leaves the store
    completely unchanged — no partial batch is ever written. (CSV/doc rules
    carry no raw turtle, so the validator is a cheap no-op for them; Turtle
    imports are round-tripped through rdflib on parse but may still embed unsafe
    SPARQL, which validate_rule_content also rejects.)
    """
    notes: list[str] = []
    generated = _generate_rules_from_file(namespace, raw, s3_key, notes=notes)
    # Validate the ENTIRE batch before reconcile persists any of it.
    for rule in generated:
        try:
            cs.validate_rule_content(rule.turtle, rule.spec)
            cs.validate_spec_compiles(rule.spec, rule.turtle, rule.source)
        except cs.RuleValidationError as e:
            raise HTTPException(422, f"imported rule {rule.name!r} is invalid: {e}") from e
    rec = cs.reconcile_imported_rules(namespace, generated)
    if rec.near_duplicates:
        notes.append(
            f"{len(rec.near_duplicates)} rule(s) repeat an existing rule and were skipped: "
            + "; ".join(rec.near_duplicates[:20])
        )
    return rec.total_pending, rec.skipped_unchanged + len(rec.near_duplicates), rec.changed, notes


def _import_warnings(added: int, skipped: int, changed: int) -> list[str]:
    """Derive the human-readable import warnings from the import counts.

    Single source of truth shared by the synchronous import response and the
    async job record, so GET /import/jobs/{id} surfaces the SAME advisory
    messages the fast CSV/Turtle path returns inline — otherwise document
    imports would drop warnings (e.g. "no rules found") silently.
    """
    warnings: list[str] = []
    if skipped:
        warnings.append(f"{skipped} rule(s) already present were skipped (unchanged).")
    if changed:
        warnings.append(
            f"{changed} rule(s) matched an existing name but changed — "
            "added as new Pending review so you can supersede the current one."
        )
    if not added and not skipped:
        warnings.append("no rules found in the uploaded file")
    return warnings


def _run_import_rules(job_id: str, namespace: str, raw: bytes, s3_key: str) -> None:
    """Background worker for document imports (LLM extraction may be slow).

    Mirrors _run_infer_rules: flips the job to running, records a terminal
    completed/failed status with the same importedCount/error/warnings shape the
    synchronous path writes, so GET /import/jobs/{id} is identical either way.
    Status is persisted to DynamoDB (update_async_job) so the poll survives a
    task recycle instead of 404ing on a vanished in-memory entry.
    """
    dynamo_store.update_async_job(_IMPORT_KIND, job_id, {"status": _STATUS_RUNNING}, namespace=namespace)
    try:
        added, skipped, changed, notes = _do_import(namespace, raw, s3_key)
    except HTTPException as e:
        _log.warning("async import rules rejected: %s", e.detail)
        dynamo_store.update_async_job(
            _IMPORT_KIND,
            job_id,
            {"status": _STATUS_FAILED, "error": str(e.detail), "errors": [str(e.detail)], "importedCount": 0},
            namespace=namespace,
        )
        return
    except Exception as e:  # noqa: BLE001
        _log.error("async import rules failed for job %s: %s", job_id, type(e).__name__, exc_info=True)
        msg = f"import failed: {type(e).__name__}"
        dynamo_store.update_async_job(
            _IMPORT_KIND,
            job_id,
            {"status": _STATUS_FAILED, "error": msg, "errors": [msg], "importedCount": 0},
            namespace=namespace,
        )
        return
    # processed/total carry the metric-aligned progress fraction. A document
    # import is a single opaque extraction pass, so total is the number of rules
    # the extractor produced (added + skipped + changed) and processed == total on
    # completion — coarse until chunked import lands, but the UI shows the same
    # fraction the Metrics import UX does.
    total = added + skipped + changed
    dynamo_store.update_async_job(
        _IMPORT_KIND,
        job_id,
        {
            "status": _STATUS_COMPLETED,
            "importedCount": added,
            "skippedUnchanged": skipped,
            "changed": changed,
            "processed": total,
            "total": total,
            "warnings": [*_import_warnings(added, skipped, changed), *notes],
        },
        namespace=namespace,
    )


@router.post("/import")
def import_rules(body: dict, namespace: str = "default"):
    """Import an uploaded file into pending-review Rules.

    CSV/Turtle imports run synchronously (fast deterministic parse) and return
    the result directly with status COMPLETED; the result is also recorded as a
    completed job so polling the returned jobId works. Document imports (.pdf/.md/.txt) invoke
    an LLM extractor that can exceed the API Gateway timeout, so they are
    dispatched to a background thread and return 202 + status IN_PROGRESS; the
    caller polls GET /import/jobs/{id} (same contract as the /infer flow). Only
    that async path persists a durable job record.
    """
    s3_key = body.get("s3Key")
    if not s3_key:
        raise HTTPException(422, "s3Key is required")
    # The key is caller-supplied and then GetObject'd; enforce it belongs to
    # this namespace before any read, or a tenant can exfiltrate another's upload.
    _assert_import_key_in_namespace(s3_key, namespace)
    # Refuse a file type no importer reads now, not through an async job after the upload is read.
    _assert_importable_extension(s3_key)
    # head_object BEFORE GetObject — reject a missing object (404) or an
    # oversize one (413) without pulling its body into memory.
    _assert_import_object_within_cap(s3_key)
    try:
        obj = dynamo_store._get_s3().get_object(Bucket=dynamo_store._S3_BUCKET, Key=s3_key)
        raw = obj["Body"].read()
        # Pin the exact object version read. On a versioned bucket a re-read (retry
        # or a future resumable import) then gets the same bytes rather than a
        # racing overwrite; recorded on the durable job for traceability. Absent on
        # an unversioned bucket — stored only when present.
        s3_version_id = obj.get("VersionId")
    except Exception as e:  # noqa: BLE001 — classify by S3 error code below
        code = _s3_error_code(e)
        if code in ("NoSuchKey", "NoSuchBucket", "404", "NotFound"):
            raise HTTPException(404, f"uploaded file not found at '{s3_key}'") from e
        # head_object already passed, so a GetObject failure here is an upstream
        # S3/transport problem, not a client error -> 502.
        raise HTTPException(502, f"could not read uploaded file: {type(e).__name__}") from e

    # Document formats: async (LLM extraction may exceed the gateway timeout).
    if not _is_sync_import(s3_key):
        job_id = str(uuid.uuid4())
        record = {
            "job_id": job_id,
            "status": _STATUS_PENDING,
            "importedCount": 0,
            "processed": 0,
            "total": 0,
            "s3_key": s3_key,
        }
        if s3_version_id:
            record["s3_version_id"] = s3_version_id
        dynamo_store.put_async_job(_IMPORT_KIND, job_id, record, namespace=namespace)
        Thread(target=_run_import_rules, args=(job_id, namespace, raw, s3_key), daemon=True).start()
        return {"jobId": job_id, "status": _wire_status(_STATUS_PENDING), "importedCount": 0, "warnings": []}

    # CSV/Turtle: synchronous (fast, deterministic) — returns the result inline and
    # also records it as a completed job so polling the jobId works.
    try:
        added, skipped, changed, notes = _do_import(namespace, raw, s3_key)
    except HTTPException as e:
        # Importers raise HTTPException with a clean, human-readable detail
        # (e.g. malformed Turtle). Re-raise as-is so the specific message/status
        # reaches the client — and so we never feed a message-less exception
        # (rdflib BadSyntax) through exc_info logging.
        _log.warning("import rules rejected: %s", e.detail)
        raise
    except Exception as e:  # noqa: BLE001
        _log.error("import rules failed: %s", type(e).__name__, exc_info=True)
        raise HTTPException(422, f"could not parse uploaded file: {type(e).__name__}") from e

    warnings = [*_import_warnings(added, skipped, changed), *notes]
    job_id = str(uuid.uuid4())
    result = {
        "importedCount": added,
        "skippedUnchanged": skipped,
        "changed": changed,
        "warnings": warnings,
    }
    # Sync imports complete inline, but the jobId is still a pollable handle: the
    # web app drives every import (sync or async) off GET /import/jobs/{id}, so
    # record the terminal result. Best-effort — the import has already been
    # committed, so a failed job write must not fail the request.
    try:
        dynamo_store.put_async_job(
            _IMPORT_KIND, job_id, {"job_id": job_id, "status": _STATUS_COMPLETED, **result}, namespace=namespace
        )
    except Exception:  # noqa: BLE001
        _log.warning("import rules: could not record sync job %s", job_id, exc_info=True)
    return {"jobId": job_id, "status": _wire_status(_STATUS_COMPLETED), **result}


@router.get("/import/jobs/{job_id}")
def get_rule_import_job(job_id: str, namespace: str = "default"):
    """Poll the status of an import job."""
    job = _safe_get_async_job(_IMPORT_KIND, job_id, namespace)
    # Namespace-prefixed PK → a foreign-namespace poll misses and 404s, matching
    # the infer poller and the proposal VALIDATE/INFER pollers. No 403 probe.
    if not job:
        raise HTTPException(404, f"import job '{job_id}' not found")
    return {
        "jobId": job_id,
        "status": _wire_status(str(job.get("status", _STATUS_PENDING))),
        "error": job.get("error"),
        "errors": job.get("errors", []),
        "importedCount": job.get("importedCount"),
        "skippedUnchanged": job.get("skippedUnchanged"),
        "changed": job.get("changed"),
        "processed": job.get("processed", 0),
        "total": job.get("total", 0),
        "warnings": job.get("warnings", []),
    }
