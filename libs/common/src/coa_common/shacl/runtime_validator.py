# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Runtime SHACL validator.

``RuntimeShaclValidator.validate`` returns a ``ValidationOutcome`` carrying per-row
``ConformanceWarning`` objects (row index, shape URI, message) plus an explicit
``SkipReason`` whenever validation did not run to completion. Validation is
**always-on and informational** at this layer: it never mutates or drops rows.
Per-request blocking is applied by the CALLER (orchestrator) using the
returned warnings — this validator only ever computes and returns them.

Every non-success outcome carries a machine-readable reason so the trace step and
EMF metrics can attribute exactly why validation did not produce warnings:

  no_shapes              namespace/version has no published shapes artifact
  no_constrained_column  none of the projected columns map to a constrained property
  pruned                 constrained columns projected, but reverse-map produced no
                         triples (e.g. aliased/renamed column did not resolve, or
                         all values were NULL)
  empty                  zero rows / zero columns to validate
  disabled               kill switch (ServiceConfig.shacl_validation_enabled=False)
  row_cap                result set exceeded SHACL_MAX_VALIDATION_ROWS (safety breaker)
  validator_error        pyshacl/rdflib raised — fail-open, query unaffected
  validator_timeout      pyshacl exceeded the per-call timeout — fail-open
  validator_saturated    the bounded SHACL executor had no free slot — shed load

``disabled``/``row_cap``/``validator_timeout``/``validator_saturated`` are set by
the caller (they concern scheduling/config the validator doesn't own); the rest are
set here. A ``success`` outcome with empty warnings means rows were validated and
all conform.

Scope: property-VALUE shapes on a directly-projected mapped column only. The
ShapeSource prunes sh:sparql, reference (sh:nodeKind/sh:class), and cross-row
cardinality (sh:maxCount) shapes at load time — none are checkable from a per-row
literal subject, so they are never evaluated here (see shape_source.py).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import structlog
from pyshacl import validate as shacl_validate
from rdflib import Graph, Namespace, URIRef
from rdflib.term import Node

from coa_common.shacl.row_to_rdf import ArtifactReadError, RowToRdf
from coa_common.shacl.safety import engine_guards_active
from coa_common.shacl.shape_source import ParsedShapes, ShapeSource

logger = structlog.get_logger(__name__)

SH = Namespace("http://www.w3.org/ns/shacl#")
_SH = str(SH)

_ROW_URN_RE = re.compile(r"^urn:row:(\d+)$")


class SkipReason(StrEnum):
    """Why a validation did not produce warnings (attached to the trace + metrics).

    A str-Enum so it serializes directly into the trace detail / EMF dimension.
    """

    NO_SHAPES = "no_shapes"
    NO_CONSTRAINED_COLUMN = "no_constrained_column"
    PRUNED = "pruned"
    EMPTY = "empty"
    DISABLED = "disabled"
    # The namespace-graph check is switched off
    # (ServiceConfig.shacl_graph_validation_enabled=False). Benign, NOT an error.
    GRAPH_VALIDATION_DISABLED = "graph_validation_disabled"
    # The Deep-Reasoning row check is switched off
    # (ServiceConfig.shacl_dr_validation_enabled=False). Benign, NOT an error.
    DR_VALIDATION_DISABLED = "dr_validation_disabled"
    # The content guardrail refused the answer, so there is nothing to check it
    # against and no instance is read. Benign, NOT an error.
    GUARDRAIL_BLOCKED = "guardrail_blocked"
    # The answer came from a path whose rows do not map to the published shapes
    # (an EvaluateMetrics answer: graph Tier 1 or a structured request). Not an
    # error, but the rows are unverified, so blocking mode withholds them.
    PATH_NOT_VALIDATED = "path_not_validated"
    # Constrained columns were projected but gave no values to check (every value
    # NULL, or none landed), while a rule could still fail on missing values
    # (sh:minCount, sh:hasValue, a SPARQL rule). Not an error, but the rows are
    # unverified, so blocking mode withholds them. Without such a rule the same
    # case is the benign PRUNED.
    VALUES_NOT_CHECKED = "values_not_checked"
    # The request had too little of its time budget left to start the check, so
    # it never ran. Not a validator fault (no timeout alarm), but the rows are
    # unverified, so blocking mode withholds them.
    DEADLINE_EXHAUSTED = "deadline_exhausted"
    ROW_CAP = "row_cap"
    # Cumulative-work breaker: rows alone are a weak proxy for pyshacl
    # cost — a small row set against many shapes/rules is just as expensive. When
    # rows × shape-or-rule count exceeds the work budget we skip BEFORE building the
    # data graph. Like ROW_CAP, not an error (no alarm), but the rows are
    # unverified, so blocking mode withholds them.
    WORK_CAP = "work_cap"
    VALIDATOR_ERROR = "validator_error"
    VALIDATOR_TIMEOUT = "validator_timeout"
    VALIDATOR_SATURATED = "validator_saturated"


# The skip reasons that signal a real production problem (vs a benign "nothing to
# check"). SINGLE SOURCE OF TRUTH: the CloudWatch error alarm sums these (via
# metrics.ERROR_REASONS, the string values) and merge_outcomes prefers one of
# these over the neutral PRUNED umbrella when plugins skip for mixed reasons
# (via plugins.merge_outcomes, the same members). Ordered by
# severity so a merged reason is deterministic.
ERROR_SKIP_REASONS: tuple[SkipReason, ...] = (
    SkipReason.VALIDATOR_ERROR,
    SkipReason.VALIDATOR_TIMEOUT,
    SkipReason.VALIDATOR_SATURATED,
)

# Skip reasons that leave the rows unverified: the errors, plus the row and
# work caps. merge_outcomes keeps one of these over a benign reason, and
# blocking mode withholds rows for them. Ordered by severity.
UNVERIFIED_SKIP_REASONS: tuple[SkipReason, ...] = (
    *ERROR_SKIP_REASONS,
    SkipReason.WORK_CAP,
    SkipReason.ROW_CAP,
    SkipReason.PATH_NOT_VALIDATED,
    SkipReason.VALUES_NOT_CHECKED,
    SkipReason.DEADLINE_EXHAUSTED,
)


def _names_property(text: str, prop_uri: str) -> bool:
    """Whether a rule's query or shape text names ``prop_uri`` (full IRI or prefixed name)."""
    if prop_uri in text:
        return True
    local = re.split(r"[#/]", prop_uri)[-1]
    return bool(local) and re.search(rf"[:#/]{re.escape(local)}(?![\w-])", text) is not None


# Work units for the cumulative-work breaker, measured with pyshacl on one core:
# a property-value constraint (sh:minCount, sh:datatype, sh:pattern, sh:in ...)
# costs about 0.045 ms per focus node, and a SPARQL constraint or rule about
# 6 ms per focus node, so one rule weighs as much as 135 value constraints. One
# unit is one value constraint checked on one row (or instance).
CONSTRAINT_WORK_UNITS = 1
RULE_WORK_UNITS = 135


def validation_work(focus_nodes: int, shapes: ParsedShapes) -> int:
    """Estimated pyshacl work for ``focus_nodes`` rows or instances against ``shapes``.

    Counted per rule, so a single cross-field rule over many rows is as visible
    to the breaker as many value constraints.
    """
    per_node = shapes.constraint_count * CONSTRAINT_WORK_UNITS + shapes.rule_count * RULE_WORK_UNITS
    return focus_nodes * max(per_node, 1)


@dataclass(frozen=True)
class ConformanceWarning:
    """One SHACL violation for one result row.

    Mirrors the Smithy ``ConformanceWarning`` shape
    (models/src/main/smithy/serve.smithy). Serialized onto the Python
    ``TraceStep.conformance_warnings`` field via ``to_dict()``.

    ``message`` is a sanitized, constraint-identity description that does NOT
    embed the offending row's literal value (a constrained column may hold PII:
    SSN, salary, email). The row index + shape/path + constraint kind are the
    actionable, non-sensitive parts we surface; the raw value is deliberately
    withheld from the trace + Playground UI.
    """

    row: int
    shape: str
    message: str
    component: str = ""
    # The REAL focus-node IRI, set only for graph-sourced (Tier-3) validation
    # where the focus node is an entity instance (e.g. ind:req-TR-1002-bad) rather
    # than a synthetic ``urn:row:{i}`` subject. Empty for the row path, which keeps
    # identity in ``row``. Lets the Playground DQ panel name the offending instance
    # for a document-driven validation. Additive to the Smithy ConformanceWarning
    # (optional ``focusNode``) — existing row consumers are unaffected.
    focus: str = ""
    # True when the violated value was DERIVED by a SHACL-AF ``sh:rule`` at query
    # time rather than asserted from a source row. Lets a consumer tell
    # "your source data is bad" from "a rule inferred something that then failed a
    # check". Derived triples are validated then DISCARDED — never returned as data.
    derived: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize the warning to a trace-safe dict (row, shape, message, component)."""
        d: dict[str, Any] = {"row": self.row, "shape": self.shape, "message": self.message}
        if self.component:
            d["component"] = self.component
        if self.focus:
            d["focusNode"] = self.focus
        if self.derived:
            d["derived"] = True
        return d


@dataclass
class ValidationOutcome:
    """Result of a validate() call.

    ``skipped`` is True when validation did not run to completion; ``skip_reason``
    then says why (always set when skipped). ``warnings`` is always safe to attach
    (empty when conforming). ``status`` is ``skipped`` or ``success`` for the trace.

    The count fields describe WHAT was checked (surfaced on the trace / UI):
    ``constraints_checked`` (property-VALUE constraints), ``rules_checked``
    (SHACL-AF rules), and ``shapes_evaluated`` (node shapes). They are 0 on a skip
    (nothing ran) and summed across plugins by ``merge_outcomes``.
    """

    skipped: bool = False
    warnings: list[ConformanceWarning] = field(default_factory=list)
    skip_reason: SkipReason | None = None
    constraints_checked: int = 0
    rules_checked: int = 0
    # Cross-field rules not checked because a column they read was not returned.
    rules_skipped_unprojected: int = 0
    shapes_evaluated: int = 0
    # Projected columns that carried NO constraint in this pass — "we validated
    # these rows" must not be read as "we validated every column of these rows".
    # Populated by the constraints plugin only; the rules plugin
    # intentionally does not gate on constrained columns so the notion does not
    # apply there. Never merged into a claim of coverage.
    unvalidated_columns: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        """Trace status: ``skipped``, ``partial`` or ``success``.

        ``partial`` means validation ran but a plugin errored or timed out, so some
        rules were not checked.
        """
        if self.skipped:
            return "skipped"
        return "partial" if self.skip_reason is not None else "success"

    @property
    def reason(self) -> str | None:
        """The skip reason's value, or ``None`` when validation was not skipped."""
        return self.skip_reason.value if self.skip_reason is not None else None

    def warnings_as_dicts(self) -> list[dict[str, Any]]:
        """Return the conformance warnings as trace-safe dicts."""
        return [w.to_dict() for w in self.warnings]

    @classmethod
    def skip(cls, reason: SkipReason) -> ValidationOutcome:
        """Build a skipped outcome carrying the given reason."""
        return cls(skipped=True, skip_reason=reason)


_TARGET_PREDICATES = (
    URIRef(_SH + "targetClass"),
    URIRef(_SH + "targetNode"),
    URIRef(_SH + "targetSubjectsOf"),
    URIRef(_SH + "targetObjectsOf"),
)


def _guards_ok(plugin: str) -> bool:
    """True when the engine guards are in place; logs an error otherwise."""
    if engine_guards_active():
        return True
    logger.error("shacl_engine_guards_inactive", plugin=plugin)
    return False


def split_shapes_by_root(shapes_graph: Graph) -> list[Graph]:
    """One shapes graph per targeted shape, each with everything that shape references.

    A referenced shape that has its own targets is copied without them, so every
    targeted shape is validated in exactly one part.
    """
    roots = sorted({s for p in _TARGET_PREDICATES for s in shapes_graph.subjects(p, None)}, key=str)
    subjects = set(shapes_graph.subjects())
    parts: list[Graph] = []
    for root in roots:
        part = Graph()
        for prefix, ns in shapes_graph.namespaces():
            part.bind(prefix, ns)
        seen = {root}
        queue = [root]
        while queue:
            node = queue.pop()
            for p, o in shapes_graph.predicate_objects(node):
                if node != root and p in _TARGET_PREDICATES:
                    continue
                part.add((node, p, o))
                if o in subjects and o not in seen:
                    seen.add(o)
                    queue.append(o)
        parts.append(part)
    return parts


class RuntimeShaclValidator:
    """Validate result rows against published SHACL shapes at query time.

    Serves as a ``ValidationPlugin`` for BOTH SHACL kinds — the same reverse-map
    + pyshacl machinery differs only by (a) which shapes artifact the injected
    ``ShapeSource`` loads and (b) whether pyshacl runs with SHACL-AF advanced
    mode:

      * ``advanced=False`` (default) — property-VALUE **constraints**
        (``sh:minCount``/``datatype``/range/``pattern``/``hasValue``).
      * ``advanced=True`` — SHACL-AF **rules** (``sh:rule``: triple + SPARQL
        rules) whose resulting ``sh:ValidationResult`` s are surfaced the same
        way as constraint violations.

    ``name`` identifies the plugin (``shacl_constraints`` / ``shacl_rules``) in
    the merged trace + logs.
    """

    def __init__(
        self,
        shape_source: ShapeSource,
        row_to_rdf: RowToRdf,
        *,
        name: str = "shacl_constraints",
        advanced: bool = False,
        max_validation_work: int = 0,
    ) -> None:
        """Store the shape source and row-to-RDF mapper, plus the plugin identity/mode.

        ``max_validation_work`` is the cumulative-work budget for the breaker:
        when > 0 and :func:`validation_work` (rows or instances × weighted
        constraint and rule count) exceeds it, ``validate`` / ``validate_graph``
        skip with ``WORK_CAP`` before running pyshacl. 0 (the default) disables
        the breaker, preserving behaviour for direct constructions / tests.
        """
        self._shape_source = shape_source
        self._row_to_rdf = row_to_rdf
        self._name = name
        self._advanced = advanced
        self._max_validation_work = max_validation_work
        # Validation fails closed (validator_error) while the guards are off;
        # say so once, loudly, when the validator is built.
        _guards_ok(name)

    def _over_work_cap(self, focus_nodes: int, shapes: ParsedShapes, namespace: str) -> bool:
        """True when a work budget is set and this run would exceed it."""
        if self._max_validation_work <= 0:
            return False
        work = validation_work(focus_nodes, shapes)
        if work <= self._max_validation_work:
            return False
        logger.info(
            "shacl_work_cap_exceeded",
            namespace=namespace,
            focus_nodes=focus_nodes,
            constraints=shapes.constraint_count,
            rules=shapes.rule_count,
            work=work,
            work_cap=self._max_validation_work,
            advanced=self._advanced,
        )
        return True

    def _missing_values_can_fail(
        self, shapes: ParsedShapes, columns: list[str], namespace: str, ontology_version: str
    ) -> bool:
        """Whether a rule could fail on the values that did not land in the data graph.

        True when the shapes hold a SPARQL rule, or a ``sh:minCount`` of 1 or more
        or a ``sh:hasValue`` on a property whose column was projected. An empty
        graph then means "not checked", not "nothing to check".
        """
        if shapes.rule_count > 0:
            return True
        graph = shapes.graph
        if graph is None:
            return False
        per_columns = getattr(self._row_to_rdf, "projected_property_uris", None)
        if not callable(per_columns):
            # No way to tell which properties were projected: treat as not checked.
            return True
        projected = per_columns(columns, namespace, ontology_version)
        for prop_shape, path in graph.subject_objects(SH.path):
            if str(path) not in projected:
                continue
            if graph.value(prop_shape, SH.hasValue) is not None:
                return True
            min_count = graph.value(prop_shape, SH.minCount)
            if min_count is not None and str(min_count).strip().isdigit() and int(str(min_count)) >= 1:
                return True
        return False

    def _run_pyshacl(
        self, data_graph: Graph, shapes_graph: Graph, namespace: str, ontology_version: str
    ) -> tuple[list[Graph], int]:
        """Run pyshacl; return the results graphs and how many shapes could not run.

        When the whole run raises, each targeted shape is run on its own so one
        broken rule cannot switch off every other rule. Shapes that still raise
        are counted, and the caller reports the outcome as partial. An empty list
        means nothing could run.
        """
        try:
            return [self._pyshacl(data_graph, shapes_graph)], 0
        except Exception as e:  # service boundary: informational feature never breaks a query
            # Log the exception TYPE only, never str(e): a pyshacl/rdflib error can
            # embed a literal from the data graph (a PII risk) into CloudWatch.
            etype = type(e)
            logger.warning(
                "shacl_validation_error",
                namespace=namespace,
                ontology_version=ontology_version,
                plugin=self._name,
                error=etype.__name__,
                error_type=f"{etype.__module__}.{etype.__qualname__}",
            )
        parts = split_shapes_by_root(shapes_graph)
        if len(parts) <= 1:
            return [], len(parts)
        results: list[Graph] = []
        failed = 0
        for part in parts:
            try:
                results.append(self._pyshacl(data_graph, part))
            except Exception as e:  # one shape failing must not hide the others
                failed += 1
                logger.warning(
                    "shacl_shape_validation_error",
                    namespace=namespace,
                    plugin=self._name,
                    error=type(e).__name__,
                )
        return results, failed

    def _pyshacl(self, data_graph: Graph, shapes_graph: Graph) -> Graph:
        _conforms, results_graph, _text = shacl_validate(
            data_graph=data_graph,
            shacl_graph=shapes_graph,
            advanced=self._advanced,
            inference="none",
            abort_on_first=False,
        )
        return results_graph

    @property
    def name(self) -> str:
        """Plugin id — ``shacl_constraints`` or ``shacl_rules``."""
        return self._name

    def has_shapes(self, namespace: str, ontology_version: str) -> bool:
        """Cheap probe: is there a non-empty shapes artifact for this (ns, ver)?

        Mirrors the ``NO_SHAPES`` short-circuit inside :meth:`validate_graph`
        (empty-or-None artifact ⇒ nothing to validate) but without running
        pyshacl, so a caller can skip expensive data-graph construction. Fail
        open: a load error returns ``True`` so the caller proceeds and the real
        validate path records the honest skip.
        """
        try:
            shapes = self._shape_source.load(namespace, ontology_version)
        except Exception:  # pragma: no cover - load is itself fail-open
            return True
        # A broken artifact counts as "has shapes" so the caller runs validation
        # and gets an explicit validator_error instead of a silent benign skip.
        return shapes.load_error or not (shapes.is_empty or shapes.graph is None)

    def validate(
        self,
        rows: list[dict[str, Any]],
        columns: list[str],
        namespace: str,
        ontology_version: str,
    ) -> ValidationOutcome:
        """Return per-row ConformanceWarnings + an explicit skip reason; never mutates ``rows``.

        Skip reasons set here: ``empty`` (no rows/columns), ``no_shapes`` (no
        artifact), ``no_constrained_column``/``pruned`` (nothing to validate after
        reverse-map), ``validator_error`` (pyshacl/rdflib raised — fail-open). The
        caller owns ``disabled``/``row_cap``/``validator_timeout``/``validator_saturated``.
        """
        if not rows or not columns:
            return ValidationOutcome.skip(SkipReason.EMPTY)
        if not _guards_ok(self._name):
            return ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)

        shapes = self._shape_source.load(namespace, ontology_version)
        if shapes.load_error:
            return ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)
        if shapes.is_empty or shapes.graph is None:
            return ValidationOutcome.skip(SkipReason.NO_SHAPES)

        # Cumulative-work breaker (see validation_work): skip WORK_CAP *before*
        # building the data graph, same fail-open contract as the row cap.
        if self._over_work_cap(len(rows), shapes, namespace):
            return ValidationOutcome.skip(SkipReason.WORK_CAP)

        try:
            return self._validate_rows(rows, columns, namespace, ontology_version, shapes)
        except ArtifactReadError:
            return ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)

    def _validate_rows(
        self,
        rows: list[dict[str, Any]],
        columns: list[str],
        namespace: str,
        ontology_version: str,
        shapes: ParsedShapes,
    ) -> ValidationOutcome:
        """The body of :meth:`validate` once shapes are loaded and the caps passed."""
        constrained = shapes.constrained_property_uris
        unvalidated: list[str] = []

        rules_checked = shapes.rule_count if self._advanced else 0
        rules_unprojected = 0
        if self._advanced:
            # SHACL-AF rules can reference ANY mapped property (a rule's
            # antecedent may span columns beyond a single constrained path), so we
            # do not apply the constraint-column gate; build the graph from all
            # projected columns and let the rule set decide what is relevant.
            only_columns: frozenset[str] | None = None
            coverage = self._rule_coverage(shapes, columns, namespace, ontology_version)
            if coverage is not None:
                # A cross-field rule is checked only when every column it reads was
                # returned; with none checked, the run checked nothing.
                rules_checked, rules_unprojected, unvalidated = coverage
                if rules_checked == 0:
                    skipped = ValidationOutcome.skip(SkipReason.NO_CONSTRAINED_COLUMN)
                    skipped.rules_skipped_unprojected = rules_unprojected
                    return skipped
        else:
            # Constraints: no projected column maps to a constrained property →
            # nothing to validate. Record the per-column verdict once and reuse it
            # so the honesty note costs no extra reverse-map lookups.
            resolved = {
                c: self._row_to_rdf.resolves_to_constrained(c, namespace, ontology_version, constrained)
                for c in columns
            }
            unvalidated = [c for c, ok in resolved.items() if not ok]
            if not any(resolved.values()):
                return ValidationOutcome.skip(SkipReason.NO_CONSTRAINED_COLUMN)
            # Build the data graph for constrained columns only (smaller graph =>
            # less pyshacl work).
            only_columns = constrained

        data_graph = self._row_to_rdf.build_graph(
            rows=rows,
            columns=columns,
            namespace=namespace,
            ontology_version=ontology_version,
            only_columns=only_columns,
        )
        # A mapped column was projected but produced no triples: e.g. every value
        # was NULL, or the column reverse-mapped by name but Ontop aliased it such
        # that no value landed. Distinct from no_constrained_column above.
        if len(data_graph) == 0:
            if self._missing_values_can_fail(shapes, columns, namespace, ontology_version):
                return ValidationOutcome.skip(SkipReason.VALUES_NOT_CHECKED)
            return ValidationOutcome.skip(SkipReason.PRUNED)

        shapes_graph = shapes.graph
        if shapes_graph is None:  # checked above; restated for the type checker
            return ValidationOutcome.skip(SkipReason.NO_SHAPES)
        results, failed = self._run_pyshacl(data_graph, shapes_graph, namespace, ontology_version)
        if not results:
            return ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)

        # Projected property URIs: columns actually asked for that map to a
        # property. Used to narrow sh:minCount so a required property whose column
        # was NOT projected (or is a FK with no literal) doesn't false-positive,
        # while a projected-but-NULL required column still fires.
        projected_uris = (
            self._row_to_rdf.projected_property_uris(columns, namespace, ontology_version)
            if hasattr(self._row_to_rdf, "projected_property_uris")
            else None
        )
        warnings = [
            w
            for results_graph in results
            for w in self._parse_results(
                results_graph,
                data_graph=data_graph if self._advanced else None,
                projected_paths=projected_uris,
            )
        ]
        # Surface WHAT was checked. A rules plugin (advanced) reports rule_count;
        # a constraints plugin reports constraint_count. shapes_evaluated is the
        # node-shape tally either way. A shape that raised makes the run partial.
        return ValidationOutcome(
            skipped=False,
            skip_reason=SkipReason.VALIDATOR_ERROR if failed else None,
            warnings=warnings,
            constraints_checked=0 if self._advanced else shapes.constraint_count,
            rules_checked=rules_checked,
            rules_skipped_unprojected=rules_unprojected,
            shapes_evaluated=shapes.shape_count,
            unvalidated_columns=unvalidated,
        )

    def _rule_coverage(
        self, shapes: ParsedShapes, columns: list[str], namespace: str, ontology_version: str
    ) -> tuple[int, int, list[str]] | None:
        """``(rules checked, rules skipped, unvalidated columns)`` for a result's columns.

        A rule (each ``sh:sparql`` / ``sh:rule``) reads the mapped properties its
        query or shape names. It counts as checked only when all of them were
        returned; one that reads none of the mapped properties counts as checked
        when any mapped column was returned. A returned column that no checked rule
        reads is unvalidated. None when the mapping can't be read.
        """
        graph = shapes.graph
        reverse = getattr(self._row_to_rdf, "_reverse_map", None)
        if graph is None or not callable(reverse):
            return None
        try:
            mapping = reverse(namespace, ontology_version) or {}
        except Exception:  # noqa: BLE001 — the graph build reports a read failure
            return None
        mapped = {p for p in (getattr(cm, "property_uri", None) for cm in mapping.values()) if p}
        per_column = getattr(self._row_to_rdf, "projected_property_uris", None)
        if not callable(per_column):
            return None
        column_props = {c: per_column([c], namespace, ontology_version) for c in columns}
        projected = set().union(*column_props.values()) if column_props else set()
        checked = skipped = 0
        read: set[str] = set()
        for owner, node in [*graph.subject_objects(SH.sparql), *graph.subject_objects(SH.rule)]:
            text = " ".join(str(o) for _p, o in graph.predicate_objects(node))
            text += " " + " ".join(str(o) for o in graph.objects(owner, SH.path))
            needs = {p for p in mapped if _names_property(text, p)}
            if needs <= projected and (needs or projected):
                checked += 1
                read |= needs
            else:
                skipped += 1
        unvalidated = [c for c in columns if not (column_props[c] & read)]
        return checked, skipped, unvalidated

    def validate_graph(
        self,
        data_graph: Graph,
        namespace: str,
        ontology_version: str,
    ) -> ValidationOutcome:
        """Validate a PREBUILT RDF data graph (Tier-3 graph source) against the shapes.

        The row path (:meth:`validate`) reverse-maps result rows into a
        ``urn:row:{i}`` graph; this entry point instead takes a graph already
        assembled from the namespace's typed A-Box instances (see
        :class:`~coa_common.shacl.tier3_graph_to_rdf.Tier3GraphToRdf`), whose focus
        nodes are the instances' real IRIs. Everything after graph construction —
        shapes load, pyshacl invocation, result parsing — is shared with the row
        path. Runs with the plugin's configured ``advanced`` mode so a single
        call covers whichever shapes artifact this validator was built for.

        Skip reasons: ``empty`` (no triples), ``no_shapes`` (no artifact),
        ``validator_error`` (pyshacl/rdflib raised — fail-open). The constraint /
        rule counts mirror :meth:`validate`.
        """
        if data_graph is None or len(data_graph) == 0:
            return ValidationOutcome.skip(SkipReason.EMPTY)
        if not _guards_ok(self._name):
            return ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)

        shapes = self._shape_source.load(namespace, ontology_version)
        if shapes.load_error:
            return ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)
        if shapes.is_empty or shapes.graph is None:
            return ValidationOutcome.skip(SkipReason.NO_SHAPES)

        # The same budget as the row path, counted per instance (focus node).
        if self._over_work_cap(len(set(data_graph.subjects())), shapes, namespace):
            return ValidationOutcome.skip(SkipReason.WORK_CAP)

        results, failed = self._run_pyshacl(data_graph, shapes.graph, namespace, ontology_version)
        if not results:
            return ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)

        # No projected-column gate for a graph source: every triple in the data
        # graph is a real asserted fact (not a reverse-mapped projection), so a
        # sh:minCount violation is genuine. Pass projected_paths=None to keep all.
        warnings = [
            w
            for results_graph in results
            for w in self._parse_results(
                results_graph,
                data_graph=data_graph if self._advanced else None,
                projected_paths=None,
            )
        ]
        return ValidationOutcome(
            skipped=False,
            skip_reason=SkipReason.VALIDATOR_ERROR if failed else None,
            warnings=warnings,
            constraints_checked=0 if self._advanced else shapes.constraint_count,
            rules_checked=shapes.rule_count if self._advanced else 0,
            shapes_evaluated=shapes.shape_count,
        )

    @staticmethod
    def _parse_results(
        results_graph: Graph,
        data_graph: Graph | None = None,
        projected_paths: frozenset[str] | None = None,
    ) -> list[ConformanceWarning]:
        """Map each ``sh:ValidationResult`` to a per-row ``ConformanceWarning``.

        The message is synthesized from the constraint component + path (NOT copied
        from pyshacl's ``sh:resultMessage``, which embeds the offending literal
        value — a PII risk for sensitive constrained columns).

        ``data_graph`` (advanced/rules mode only) is the ORIGINAL row graph, used to
        flag derived-value violations: when ``advanced=True`` pyshacl executes
        ``sh:rule`` and validates the post-inference graph, so a violation can be
        reported against a triple that no source row asserted. If the
        ``(focusNode, resultPath)`` pair is absent from the original graph, the
        value was derived by a rule — recorded as ``derived=True``.
        pyshacl does not mutate the caller's graph, so this comparison is sound.

        ``projected_paths`` is the set of property URIs whose COLUMN was projected
        by the query and resolves to a mapping. A ``sh:minCount`` violation on a
        path NOT in this set is a false positive: the column was not projected
        (partial projection — the NL->SQL generator is instructed to select only
        the columns a question needs) or the property only appears as a foreign
        key (mapped via ``rr:parentTriplesMap`` to an IRI with no literal object
        map, so no reverse-map entry). A projected-but-NULL required column KEEPS
        its property URI in this set, so a genuinely-missing required value still
        fires minCount. Value-level components (datatype, in, pattern) fire only on
        an emitted value and are never suppressed (projection-aware minCount).
        """
        warnings: list[ConformanceWarning] = []
        # Stable ordinal assigned to each distinct IRI focus node (graph source),
        # so group_violations' distinct-row counting still works when the focus is
        # an entity IRI rather than a urn:row:{N} subject. Insertion order gives a
        # deterministic, low integer per instance.
        iri_rows: dict[str, int] = {}
        rule_labels = _rule_labels(results_graph)
        for result in results_graph.subjects(predicate=SH.resultSeverity):
            focus = next(results_graph.objects(result, SH.focusNode), None)
            source_shape = next(results_graph.objects(result, SH.sourceShape), None)
            path = next(results_graph.objects(result, SH.resultPath), None)
            component = next(results_graph.objects(result, SH.sourceConstraintComponent), None)

            row = _row_index(focus)
            focus_iri = ""
            if row is None:
                # Not a urn:row:{N} subject. A graph-sourced validation's focus is
                # the entity IRI itself — accept it, carry the IRI on the warning,
                # and synthesize a stable ordinal for grouping. A None or BNode
                # focus (no stable identity to surface) is still skipped.
                focus_str = str(focus) if focus is not None else ""
                if not focus_str or focus_str.startswith("_:"):
                    continue
                focus_iri = focus_str
                row = iri_rows.setdefault(focus_str, len(iri_rows))

            # Projection-aware suppression for ABSENCE-triggered components. Two
            # SHACL components fire when the constrained path carries NO value on
            # the focus node, which — on the relational row path — happens whenever
            # the column was simply NOT projected, NOT because the data is bad:
            #   * sh:minCount  — "required value is missing"
            #   * sh:hasValue  — "the required value must be present AND equal"; an
            #     ABSENT path fails it on EVERY targeted node, so a shape whose
            #     column is unprojected over-flags all rows. A projected-but-NULL
            #     column KEEPS its URI in projected_paths
            #     (build_graph emits nothing for NULL but resolves_to_constrained
            #     still maps it), so a genuinely-wrong/absent value still fires.
            # Value-LOCAL components (datatype, in, pattern, min/maxInclusive) fire
            # only on an emitted value, so they are correctly unaffected and must
            # NOT be suppressed — e.g. sh:in on a projected `status` fires per bad
            # row exactly as intended.
            if (
                projected_paths is not None
                and component in (SH.MinCountConstraintComponent, SH.HasValueConstraintComponent)
                and path is not None
                and str(path) not in projected_paths
            ):
                continue

            # Prefer the constrained property path as the "shape" identifier the
            # user cares about (which column violated), falling back to the shape
            # node then the constraint component.
            shape_id = str(path) if path is not None else _rule_label(source_shape, rule_labels)
            # Sanitized message: constraint identity only, never the row's value.
            msg = _sanitized_message(component, path)
            derived = False
            if data_graph is not None and path is not None:
                # Absent from the asserted row graph => the rule derived it.
                derived = (focus, path, None) not in data_graph
            warnings.append(
                ConformanceWarning(
                    row=row,
                    shape=shape_id,
                    message=msg,
                    component=_local_name(component),
                    focus=focus_iri,
                    derived=derived,
                )
            )

        warnings.sort(key=lambda w: (w.row, w.shape))
        return warnings


def _row_index(focus_node: Node | None) -> int | None:
    if focus_node is None:
        return None
    m = _ROW_URN_RE.match(str(focus_node))
    return int(m.group(1)) if m else None


# Cap on the number of raw per-row ConformanceWarnings serialized onto the trace.
# The exact per-(shape, constraint) totals are carried separately by
# ``group_violations`` (computed over the FULL set), so a large violation set
# doesn't bloat the response payload while the grouped summary stays accurate.
MAX_SERIALIZED_WARNINGS = 200

# Cap on the number of column names listed in the ``unvalidatedColumns`` honesty
# note. A wide projection with few constraints would otherwise list
# hundreds of names on every trace; ``unvalidatedColumnCount`` always carries the
# exact total alongside the truncated list.
MAX_UNVALIDATED_COLUMNS = 50


def group_violations(warnings: list[ConformanceWarning]) -> list[dict[str, Any]]:
    """Aggregate warnings by (shape, constraint component) with DISTINCT-row counts.

    Returns ``[{shape, component, rowCount}]`` sorted by descending row count then
    shape, computed over the FULL warning set (so the grouped totals stay exact
    even when the raw per-row list is capped by ``MAX_SERIALIZED_WARNINGS``). A
    row that violates two constraints in the same group is counted once for that
    group. ``shape`` is the (still plugin-prefixed) id the warning carries; the UI
    shortens it for display.
    """
    groups: dict[tuple[str, str], set[int]] = {}
    for w in warnings:
        key = (w.shape, w.component)
        groups.setdefault(key, set()).add(w.row)
    # Sort on the typed source values (count desc, shape asc) BEFORE projecting
    # to the dict, so mypy sees ints/strs rather than dict[str, object] values.
    ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0][0]))
    out = [{"shape": shape, "component": component, "rowCount": len(rows)} for (shape, component), rows in ordered]
    return out


# Map SHACL constraint components to a short, value-free human phrase.
_COMPONENT_PHRASE: dict[str, str] = {
    "MinInclusiveConstraintComponent": "below the allowed minimum",
    "MinExclusiveConstraintComponent": "at or below the allowed minimum",
    "MaxInclusiveConstraintComponent": "above the allowed maximum",
    "MaxExclusiveConstraintComponent": "at or above the allowed maximum",
    "DatatypeConstraintComponent": "wrong data type",
    "PatternConstraintComponent": "does not match the required format",
    "MinCountConstraintComponent": "required value is missing",
    "HasValueConstraintComponent": "not the required value",
    "MaxCountConstraintComponent": "has more values than allowed",
    "MinLengthConstraintComponent": "too short",
    "MaxLengthConstraintComponent": "too long",
    "InConstraintComponent": "not an allowed value",
    "SPARQLConstraintComponent": "breaks a cross-field rule",
}

# Used when a component has no phrase above. Never carries a component id.
_GENERIC_PHRASE = "breaks a rule"

# Group label for a violation with no ``sh:path`` (a cross-field rule). The
# shape's own IRI is an internal identifier and is never surfaced.
CROSS_FIELD_RULE_LABEL = "cross-field rule"


def _rule_labels(results_graph: Graph) -> dict[str, str]:
    """Stable plain labels for the shapes behind path-less results.

    One such shape is "cross-field rule"; several are "cross-field rule 1",
    "cross-field rule 2", ... in IRI order, so distinct rules stay distinct in
    the grouped summary without exposing their identifiers.
    """
    shapes = sorted(
        {
            str(shape)
            for result in results_graph.subjects(predicate=SH.resultSeverity)
            if next(results_graph.objects(result, SH.resultPath), None) is None
            and (shape := next(results_graph.objects(result, SH.sourceShape), None)) is not None
        }
    )
    if len(shapes) <= 1:
        return {shape: CROSS_FIELD_RULE_LABEL for shape in shapes}
    return {shape: f"{CROSS_FIELD_RULE_LABEL} {i}" for i, shape in enumerate(shapes, start=1)}


def _rule_label(source_shape: Node | None, labels: dict[str, str]) -> str:
    return labels.get(str(source_shape), CROSS_FIELD_RULE_LABEL) if source_shape is not None else CROSS_FIELD_RULE_LABEL


def _local_name(node: Node | None) -> str:
    if node is None:
        return ""
    s = str(node)
    cut = max(s.rfind("#"), s.rfind("/"))
    return s[cut + 1 :] if 0 <= cut < len(s) - 1 else s


def _sanitized_message(component: Node | None, path: Node | None) -> str:
    """Build a value-free violation message: '<column> <constraint phrase>'.

    Never includes the offending row value (PII-safe). Falls back to a generic phrase, never a
    component or shape identifier.
    """
    comp_local = _local_name(component)
    phrase = _COMPONENT_PHRASE.get(comp_local) or _GENERIC_PHRASE
    col = _local_name(path)
    return f"{col}: {phrase}" if col else phrase


__all__ = [
    "ConformanceWarning",
    "MAX_SERIALIZED_WARNINGS",
    "RuntimeShaclValidator",
    "SkipReason",
    "ValidationOutcome",
    "group_violations",
]
