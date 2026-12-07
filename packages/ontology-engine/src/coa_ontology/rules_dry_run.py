# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authoring-time Rule dry-run.

Validate a Rule against a bounded SAMPLE of the namespace's data WITHOUT
publishing or enabling it.

Non-destructive preview:

* The pure validator core lives in ``coa_common.shacl`` and is the SAME code the
  serve query-time path runs, so a dry-run's verdict matches production.
* Unstructured (Tier-3 graph) validation runs IN-ENGINE: the engine already
  has Neptune access, so we build the instance graph here and never call serve.
* We validate against JUST the Rule being previewed (its compiled turtle), not
  the published artifact — so an un-published / pending Rule can be tried first.

Four per-Rule outcome states (what the UI renders):

* ``conforms``       — validated against a non-empty sample, zero violations.
* ``violations``     — N violations, with up to ``_MAX_EXAMPLES`` offender rows.
* ``not_evaluable``  — nothing to judge: empty KG / no data for the class
                       (``EMPTY``) or the Rule compiled to no shapes
                       (``NO_SHAPES``).
* ``error``          — validation could not run (``VALIDATOR_ERROR`` / a build or
                       SPARQL failure). The Rule is never mutated.

``conforms`` ALWAYS carries ``sampleSize`` so the UI can say "no violations in a
sample of N" and never imply a full-population proof.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import structlog
from coa_common.shacl import (
    ParsedShapes,
    RuntimeShaclValidator,
    SkipReason,
    Tier3GraphToRdf,
    ValidationOutcome,
    parse_constraint_shapes,
    parse_rule_shapes,
)
from rdflib import RDF, RDFS, URIRef

import coa_ontology.rules_store as cs
from coa_ontology.stores.neptune_db_graph import _namespace_graph_prefix, _sparql_query

_log = structlog.get_logger(__name__)

# Bound the number of example offenders returned per Rule — enough for the UI to
# show "here's what tripped" without shipping the whole violation set.
_MAX_EXAMPLES = 10

# How long one Rule's validation may run before the dry-run reports it as an
# error and moves on. A thread cannot be stopped, so a validation that runs over
# keeps its executor thread until it finishes; the small dedicated pool bounds
# how many can pile up. Running validation in a killable worker process is the
# follow-up that removes this.
RULE_VALIDATION_TIMEOUT_S = 30.0
_VALIDATION_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dry-run-shacl")
REASON_TIMEOUT = "timeout"


# ── Result states ─────────────────────────────────────────────────────────
STATE_CONFORMS = "conforms"
STATE_VIOLATIONS = "violations"
STATE_NOT_EVALUABLE = "not_evaluable"
STATE_ERROR = "error"
REASON_NO_DEFINITION = "no_definition"
REASON_NO_DATA = "no_data"
REASON_GRAPH_BUILD_FAILED = "graph_build_failed"
_SH_TARGET_CLASS = URIRef("http://www.w3.org/ns/shacl#targetClass")

# Map a validator SkipReason onto the UI's four-state model. EMPTY / NO_SHAPES are
# "nothing to judge" (not_evaluable); any other skip reason is a couldn't-run
# (error), surfaced honestly rather than shown as a false green.
_NOT_EVALUABLE_SKIPS = {SkipReason.EMPTY, SkipReason.NO_SHAPES}


class _SingleRuleShapeSource:
    """In-memory ``ShapeSource`` whose ``load`` returns ONE Rule's compiled shapes.

    A dry-run judges the single (possibly un-published) Rule being previewed,
    compiled to turtle with the SAME parser the published path uses so the shapes
    are byte-for-byte what publishing would emit.
    """

    def __init__(self, shapes: ParsedShapes) -> None:
        self._shapes = shapes

    def load(self, namespace: str, ontology_version: str) -> ParsedShapes:  # noqa: ARG002
        return self._shapes


class _EngineGraphClientAdapter:
    """Adapt the engine's SYNC ``_sparql_query`` to ``Tier3GraphToRdf``'s async client contract.

    Bridges two gaps without importing serve code: sync→async (via a worker thread)
    and the two result shapes the builder reads: flat ``{var: value}`` rows
    (``query``, used for the graph-IRI lookup) and the raw SPARQL JSON bindings
    (``query_bindings``, used for the instance triples, so each term keeps its type).
    """

    def __init__(self, sparql_query: Any) -> None:
        self._sparql_query = sparql_query

    async def _bindings(self, sparql: str) -> list[dict[str, Any]]:
        # _sparql_query is blocking httpx; run it off the event loop so the worker
        # thread's loop is never stalled. max_results is enforced by the LIMIT the
        # caller already baked into the SELECT body, so it's advisory here.
        raw = await asyncio.to_thread(self._sparql_query, sparql)
        return (raw or {}).get("results", {}).get("bindings", []) or []

    async def query(self, sparql: str, *, max_results: int = 0) -> list[dict[str, str]]:  # noqa: ARG002
        """Run a SELECT and return flat ``{var: value}`` rows."""
        return [{var: cell.get("value", "") for var, cell in b.items()} for b in await self._bindings(sparql)]

    async def query_bindings(self, sparql: str, *, max_results: int = 0) -> list[dict[str, Any]]:  # noqa: ARG002
        """Run a SELECT and return the raw binding objects (``type``, ``value``, ``datatype``, ``xml:lang``)."""
        return [{var: cell for var, cell in b.items() if isinstance(cell, dict)} for b in await self._bindings(sparql)]


def _compile_rule_shapes(namespace: str, rule: cs.Rule) -> ParsedShapes:
    """Compile ONE Rule to turtle and parse it into shapes for the validator.

    Rule-kind Rules (sh:sparql / SHACL-AF) must be parsed + validated in advanced
    mode; constraint-kind Rules use the value-constraint parser. Returning an
    empty ``ParsedShapes`` (``is_empty``) makes the validator skip with NO_SHAPES,
    which the worker maps to ``not_evaluable``.
    """
    turtle = cs.compile_rule_to_turtle(namespace, rule)
    if not turtle or not turtle.strip():
        return ParsedShapes(graph=None, constrained_property_uris=frozenset(), shape_count=0)
    if rule.kind == cs.KIND_CROSS_FIELD:
        return parse_rule_shapes(turtle)
    return parse_constraint_shapes(turtle)


def _target_classes(shapes: ParsedShapes) -> set[URIRef]:
    """The ``sh:targetClass`` values of the rule's shapes (empty when it has none)."""
    if getattr(shapes, "graph", None) is None:
        return set()
    return {o for o in shapes.graph.objects(None, _SH_TARGET_CLASS) if isinstance(o, URIRef)}


def _target_instances(data_graph: Any, targets: set[URIRef]) -> set[Any]:
    """Instances of the target classes, and of any subclass the graph declares (``rdfs:subClassOf``).

    SHACL's ``sh:targetClass`` covers a class's subclasses, so a sample that
    holds only subclass instances still has instances to check.
    """
    classes: set[Any] = set()
    for cls in targets:
        classes.update(data_graph.transitive_subjects(RDFS.subClassOf, cls))
    return {s for cls in classes for s in data_graph.subjects(RDF.type, cls)}


def _base_result(rule: cs.Rule, sample_size: int = 0) -> dict:
    """The fields EVERY per-Rule result carries, whatever its status.

    Single source of truth for the result record's identity columns so the four
    status branches (and the two early error returns in ``_dry_run_one``) can't
    drift their field sets. Callers spread this and add ``status`` + the
    status-specific keys (``reason`` / ``violationCount`` / ``examples``).
    """
    return {
        "ruleId": rule.rule_id,
        "name": rule.name,
        "kind": rule.kind,
        "sampleSize": sample_size,
    }


def _error_result(rule: cs.Rule, reason: str) -> dict:
    """A per-Rule ``error`` result (sampleSize 0 — nothing was validated)."""
    return {**_base_result(rule), "status": STATE_ERROR, "reason": reason}


def _outcome_to_result(rule: cs.Rule, outcome: ValidationOutcome, sample_size: int) -> dict:
    """Map a ``ValidationOutcome`` + sample size onto one UI result record."""
    base = _base_result(rule, sample_size)
    if outcome.skipped:
        if outcome.skip_reason in _NOT_EVALUABLE_SKIPS:
            reason = "no_data" if outcome.skip_reason == SkipReason.EMPTY else "no_shapes"
            return {**base, "status": STATE_NOT_EVALUABLE, "reason": reason}
        # A non-"nothing to judge" skip (e.g. VALIDATOR_ERROR): couldn't run -> error.
        return {
            **base,
            "status": STATE_ERROR,
            "reason": str(getattr(outcome.skip_reason, "value", outcome.skip_reason)),
        }
    if not outcome.warnings:
        return {**base, "status": STATE_CONFORMS, "violationCount": 0}
    # Build example offenders from the RAW warnings (each a ConformanceWarning with
    # a real focus-node IRI for graph-sourced validation). Messages are already
    # sanitized (value-free) by the validator, so they're safe to surface.
    examples = [
        {
            "focusNode": w.focus,
            "shapeUri": w.shape,
            "message": w.message,
        }
        for w in outcome.warnings[:_MAX_EXAMPLES]
    ]
    return {
        **base,
        "status": STATE_VIOLATIONS,
        "violationCount": len(outcome.warnings),
        "examples": examples,
    }


async def _dry_run_one(
    namespace: str,
    rule: cs.Rule,
    graph_client: Any,
    ontology_version: str,
    sample_limit: int,
) -> dict:
    """Build the sample graph once and validate ONE Rule against it.

    Any failure building the graph or compiling the Rule is caught and surfaced
    as an ``error`` result (never raised) so one bad Rule can't fail the batch
    and the Rule is never mutated.
    """
    try:
        shapes = _compile_rule_shapes(namespace, rule)
    except cs.RuleUnderSpecifiedError:
        # Description-only Rule (e.g. from a CSV or document import): there is
        # nothing to run yet — "not evaluable", not a failure to run.
        return {**_base_result(rule), "status": STATE_NOT_EVALUABLE, "reason": REASON_NO_DEFINITION}
    except Exception as e:  # noqa: BLE001
        _log.warning("dry_run_compile_failed", rule_id=rule.rule_id, error=type(e).__name__)
        return _error_result(rule, "compile_failed")

    validator = RuntimeShaclValidator(
        shape_source=_SingleRuleShapeSource(shapes),
        row_to_rdf=None,  # graph-source path never reverse-maps rows
        name="shacl_rules" if rule.kind == cs.KIND_CROSS_FIELD else "shacl_constraints",
        advanced=(rule.kind == cs.KIND_CROSS_FIELD),
    )

    try:
        prefix = _namespace_graph_prefix(namespace)
        builder = Tier3GraphToRdf(graph_client, max_triples=sample_limit)
        data_graph = await builder.build_graph(namespace, prefix)
    except Exception as e:  # noqa: BLE001
        _log.warning("dry_run_graph_build_failed", namespace=namespace, error=type(e).__name__)
        return _error_result(rule, REASON_GRAPH_BUILD_FAILED)
    if builder.fetch_failed:
        # The builder is fail-open (an empty graph) for serve; here an empty graph
        # from a failed read would read as "no data", so report that it couldn't run.
        return _error_result(rule, REASON_GRAPH_BUILD_FAILED)

    targets = _target_classes(shapes)
    if targets and data_graph is not None:
        # Only instances of the rule's target class are checked. With none in the
        # sample (a structured-only namespace keeps its rows in tables, not the
        # graph), "conforms" would claim a check that never ran.
        sample_size = len(_target_instances(data_graph, targets))
        if sample_size == 0:
            return {**_base_result(rule), "status": STATE_NOT_EVALUABLE, "reason": REASON_NO_DATA}
    else:
        sample_size = len(set(data_graph.subjects())) if data_graph is not None else 0
    # A dedicated executor, not the loop default: asyncio.run waits for the
    # default executor on exit, which would hold the job open behind a run that
    # timed out.
    loop = asyncio.get_running_loop()
    work = loop.run_in_executor(_VALIDATION_EXECUTOR, validator.validate_graph, data_graph, namespace, ontology_version)
    try:
        outcome = await asyncio.wait_for(work, timeout=RULE_VALIDATION_TIMEOUT_S)
    except TimeoutError:
        _log.warning("dry_run_validation_timeout", rule_id=rule.rule_id, timeout_s=RULE_VALIDATION_TIMEOUT_S)
        return _error_result(rule, REASON_TIMEOUT)
    return _outcome_to_result(rule, outcome, sample_size)


def default_graph_client_factory() -> _EngineGraphClientAdapter:
    """Build the default graph client the dry-run worker queries Neptune through.

    Wraps the engine's module-level ``_sparql_query`` in the async ``.query``
    adapter ``Tier3GraphToRdf`` expects. Separated out so tests can inject a fake
    client factory instead of hitting Neptune.
    """
    return _EngineGraphClientAdapter(_sparql_query)


def run_dry_run_job(
    jobs: dict[str, dict],
    job_id: str,
    namespace: str,
    rule_id: str | None,
    sample_limit: int,
    graph_client_factory: Any,
) -> None:
    """Background worker: dry-run one Rule (``rule_id``) or all PENDING_REVIEW.

    Writes ``status`` / ``results`` / ``warnings`` / ``error`` onto the job record.
    A JOB-level failure (bad namespace, no graph client) sets ``status=failed`` +
    ``error``; per-Rule soft outcomes live inside ``results`` so the job itself
    still completes.
    """
    job = jobs.get(job_id)
    if not job:
        return
    job["status"] = "running"
    try:
        # Resolve the Rule set. Single-Rule preview validates exactly that Rule;
        # batch validates every PENDING_REVIEW Rule (the reviewer-queue sweep).
        if rule_id:
            rule = cs.get_rule(namespace, rule_id)  # raises if missing
            rules = [rule]
        else:
            rules = cs.list_rules(namespace, status=cs.STATUS_PENDING)

        warnings: list[str] = []
        if not rules:
            job["status"] = "completed"
            job["results"] = []
            job["warnings"] = ["No pending rules to validate in this namespace."]
            return

        _resolved = cs.resolve_namespace_ontology(namespace)
        ontology_version = _resolved[1] if _resolved else "latest"
        graph_client = graph_client_factory()

        async def _run_all() -> list[dict]:
            return [await _dry_run_one(namespace, c, graph_client, ontology_version, sample_limit) for c in rules]

        results = asyncio.run(_run_all())

        not_evaluable = [r for r in results if r["status"] == STATE_NOT_EVALUABLE]
        if any(r.get("reason") == REASON_NO_DEFINITION for r in not_evaluable):
            warnings.append("Some rules have no runnable definition yet — add their rule logic to validate them.")
        if any(r.get("reason") != REASON_NO_DEFINITION for r in not_evaluable):
            warnings.append(
                "Some rules could not be evaluated — the namespace has no sampled data for their target class yet."
            )
        job["status"] = "completed"
        job["results"] = results
        job["warnings"] = warnings
    except KeyError:
        job["status"] = "failed"
        job["error"] = f"Rule '{rule_id}' not found in namespace '{namespace}'."
    except Exception as e:  # noqa: BLE001
        _log.error("dry_run_job_failed", job_id=job_id, error=type(e).__name__, exc_info=True)
        job["status"] = "failed"
        job["error"] = f"Dry-run failed: {type(e).__name__}"
