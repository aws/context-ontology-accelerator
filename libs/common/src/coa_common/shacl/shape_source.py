# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shape source.

``ShapeSource`` loads and PRE-PARSES the published compiled-SHACL turtle artifact
for a namespace, builds the ``sh:targetClass`` -> constrained-property-URI index
used for the shape-pruning early-exit, filters to property-based shapes, and
caches the parsed ``rdflib.Graph`` keyed by ontology version.

Implementation notes:
- The compiled shapes artifact is NET-NEW; induction publishes only the
  ConstraintConfig JSON today. It is published under a DISTINCT artifact name
  (``shacl``) to avoid clobbering the JSON ``constraints`` artifact (which is
  itself stored as ``constraints.ttl``).
- ``clients/ttl_cache.py:TtlLruCache`` is generic (time-TTL + LRU). We key it by
  ``(namespace, ontology_version)``. NOTE: serve currently resolves shapes under
  the ``"latest"`` namespace-live pointer (no concrete per-publish version string
  reaches the cache today), so a re-publish under ``"latest"`` is picked up when
  the entry's TTL (``_SHAPES_TTL_S``) expires — NOT instantly. True zero-downtime
  version-keyed reload is a follow-up that requires threading a real ontology
  version through the strategy path. The interface is ready
  for it: pass a concrete version and each publish becomes a distinct cache entry.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

import structlog
from rdflib import RDF, BNode, Graph, Literal, Namespace
from rdflib.namespace import XSD
from rdflib.term import Node

from coa_common.shacl.rule_identity import RuleRef, rule_refs_by_shape, rule_sort_key
from coa_common.shacl.safety import ensure_query_prefixes, screen_shapes_graph
from coa_common.ttl_cache import TtlLruCache

logger = structlog.get_logger(__name__)

SH = Namespace("http://www.w3.org/ns/shacl#")

# Property-VALUE constraint predicates that are runtime-evaluable against a row
# rendered as a typed LITERAL ("property-based shapes only").
#
# Deliberately EXCLUDES sh:nodeKind / sh:class (emitted by induction's REFERENCE
# constraint as `sh:nodeKind sh:IRI` + `sh:class`): serve renders every column
# value as a literal (row_to_rdf.build_graph), never a resolvable IRI, so a
# nodeKind/class shape would violate on 100% of conforming reference rows — a
# guaranteed false positive. Reference/FK integrity is not checkable from a
# single projected literal value at query time (it needs the referent to exist),
# so those shapes are pruned here and left to publish-time / future A-Box sweeps.
# Node-level sh:sparql checks belong to the rules artifact, not this one.
#
# Also EXCLUDES sh:maxCount: the runtime model gives each
# result row its own `urn:row:{i}` subject, so a single subject only ever carries
# 0 or 1 value per property. A cross-row cardinality/uniqueness constraint
# (`sh:maxCount 1` backing a source UNIQUE, or a multi-valued-property bound)
# therefore passes VACUOUSLY at runtime even when duplicates exist across the row
# set — a FALSE NEGATIVE, worse than an honest skip. Rather than imply we checked
# uniqueness, maxCount shapes are pruned from the runtime set and left to the
# whole-A-Box sweep / statically-decidable publish-time path. sh:minCount
# is KEPT: "value present in this row" is a genuine per-row check.
# sh:class / sh:nodeKind (see above): dropped from every shape serve keeps, not
# only from shapes that carry nothing else, since beside a checked component
# they would still fail every correct row.
_ROW_UNCHECKABLE = frozenset({SH["class"], SH.nodeKind})

_PROPERTY_CONSTRAINT_PREDICATES: frozenset[str] = frozenset(
    str(SH[p])
    for p in (
        "minCount",
        "datatype",
        "minInclusive",
        "maxInclusive",
        "minExclusive",
        "maxExclusive",
        # String length is decided from the single value too.
        "minLength",
        "maxLength",
        "pattern",
        "hasValue",
        # sh:in is a per-VALUE allowed-set membership check (enum), decidable from
        # the single projected value, so it is runtime-evaluable like the above.
        "in",
        # A property-level SPARQL check on the focus node's own value (the
        # compiler emits one for a numeric "is one of", compared in value space).
        "sparql",
    )
)

# Cache tuning: shapes are small and change only on publish. The artifact key is
# resolved under the "latest" namespace-live pointer, so a re-publish reuses the
# same key — a short TTL bounds how long a stale shape set is served after a
# re-publish (there is no explicit version string to invalidate on today).
_SHAPES_TTL_S = 120.0
_SHAPES_MAX_NAMESPACES = 256


class ParsedShapes:
    """Pre-parsed property-based shapes graph + the constrained-property index.

    Attributes:
        graph: the parsed rdflib.Graph containing ONLY property-based shapes
            (sh:sparql shapes filtered out). ``None`` when the namespace has no
            shapes artifact.
        constrained_property_uris: union of property URIs (``sh:path`` targets)
            that any property shape constrains -- drives the pruning early-exit.
        shape_count: number of ``sh:NodeShape`` s in the graph handed to pyshacl
            (the "shapes" figure surfaced on the trace).
        constraint_count: number of runtime-evaluable property-VALUE constraints
            (property shapes × their constraint predicates) — the "constraints
            checked" figure. Zero for a rules artifact.
        rule_count: number of SHACL-AF rule constructs (``sh:sparql`` +
            ``sh:rule``) — the "rules checked" figure. Zero for a constraints
            artifact.
        load_error: True when the artifact exists but could not be read or
            parsed (or failed the load-time safety screen). The validator reports
            this as ``validator_error`` rather than a benign "no shapes", so a
            broken artifact never silently disables enforcement.
        shape_rules: the rule behind each shape that carries a publish-time mark
            (``coa:ruleId`` / ``coa:ruleName``), so a violated shape is reported by
            the rule's name. Empty for an artifact published before the marks.
        rules: the distinct marked rules whose shapes are evaluated, sorted by name.
        rule_paths: for a constraints artifact, the properties each rule constrains
            (a rule counts as checked on a result only when one of them was returned).
    """

    __slots__ = (
        "graph",
        "constrained_property_uris",
        "shape_count",
        "constraint_count",
        "rule_count",
        "load_error",
        "shape_rules",
        "rules",
        "rule_paths",
    )

    def __init__(
        self,
        graph: Graph | None = None,
        constrained_property_uris: frozenset[str] = frozenset(),
        shape_count: int = 0,
        constraint_count: int = 0,
        rule_count: int = 0,
        load_error: bool = False,
        shape_rules: dict[Node, RuleRef] | None = None,
        rules: tuple[RuleRef, ...] = (),
        rule_paths: dict[RuleRef, frozenset[str]] | None = None,
    ) -> None:
        """Store the shapes graph, constrained property URIs, counts and rule marks."""
        self.load_error = load_error
        self.shape_rules = shape_rules or {}
        self.rules = rules
        self.rule_paths = rule_paths or {}
        self.graph = graph
        self.constrained_property_uris = constrained_property_uris
        self.shape_count = shape_count
        self.constraint_count = constraint_count
        self.rule_count = rule_count

    @property
    def is_empty(self) -> bool:
        """True when no constrained properties exist (validation is a no-op)."""
        return not self.constrained_property_uris


_EMPTY = ParsedShapes()
# An artifact that exists but could not be read, parsed or safety-screened. Not
# cached, so a corrected republish is picked up on the next query.
_LOAD_ERROR = ParsedShapes(load_error=True)


class ShapeSource(Protocol):
    """Loads + pre-parses published SHACL shapes for a namespace, version-keyed."""

    def load(self, namespace: str, ontology_version: str) -> ParsedShapes:
        """Return the parsed shapes + pruning index for (namespace, version).

        Cached per (namespace, ontology version); one artifact fetch + parse per
        version, then zero I/O. Returns an empty ``ParsedShapes`` (no-op) when no
        shapes artifact exists for the namespace.
        """
        ...


def _collect_bnode_subtree(g: Graph, root, acc: set) -> None:
    """Collect all triples reachable from ``root`` through blank-node objects.

    A property shape can nest blank nodes (notably ``sh:in`` -> rdf:List of
    rdf:first/rdf:rest bnodes). To copy a property shape into the pruned graph we
    must carry its whole bnode subtree, or ``sh:in`` lists arrive truncated.
    """
    for p, o in g.predicate_objects(root):
        triple = (root, p, o)
        if triple in acc:
            continue
        acc.add(triple)
        if isinstance(o, BNode):
            _collect_bnode_subtree(g, o, acc)


def _parse_and_index(shapes_ttl: str) -> ParsedShapes:
    """Parse compiled SHACL turtle into a property-based shapes graph + index.

     Filters to property shapes carrying a runtime-evaluable constraint predicate
    ; collects the set of constrained ``sh:path`` URIs for pruning and
     the targetClass->nodeShape map. Property shapes are typically blank nodes
     hung off a node shape via ``sh:property``.

     Graph pruning: the graph HANDED TO PYSHACL is
     rebuilt to contain ONLY node shapes + the runtime-evaluable property shapes.
     Property shapes whose only constraints are sh:nodeKind / sh:class (REFERENCE),
     sh:maxCount (cross-row cardinality) or sh:sparql are DROPPED here — the design
     said so and the docstrings above describe it, but the earlier implementation
     returned the WHOLE artifact, so those shapes fired on 100% of conforming rows
     (a well-formed FK produces no literal triple -> minCount/nodeKind false
     positive; a UNIQUE maxCount passes vacuously with one subject per row). Only
     the pruning *index* had been built; the graph filter is restored below.
    """
    full = Graph()
    full.parse(data=shapes_ttl, format="turtle")
    # The same prefix synthesis as save, Publish and the rules artifact, so a
    # query that passed there is screened and run with the same prefixes here.
    ensure_query_prefixes(full)
    # Re-screen at load: a tampered or legacy artifact fails closed (load error).
    screen_shapes_graph(full)
    _type_simple_literals(full)
    shape_rules = rule_refs_by_shape(full)

    constrained: set[str] = set()
    constraint_count = 0
    # Distinct NodeShapes that actually carry a runtime-relevant constraint —
    # this is the "shapes evaluated" figure: a NodeShape can carry a constraint
    # with or without an sh:targetClass, and counting per-shape avoids the
    # last-writer-wins collapse a targetClass→shape map would introduce.
    constrained_shapes: set[str] = set()

    # Property shapes (blank/URI nodes hung off a node shape via sh:property) that
    # carry >=1 runtime-evaluable predicate — the ONLY ones kept in the pruned
    # graph. Everything else (nodeKind/class/maxCount/sparql-only) is dropped.
    kept_prop_shapes: set = set()
    # The properties each marked rule constrains, from the property shapes kept above.
    rule_paths: dict[RuleRef, set[str]] = {}

    # A property shape is runtime-relevant if it has an sh:path AND at least one
    # property-based constraint predicate. Collect its path into the index, and
    # count each runtime-evaluable constraint predicate it carries (a single
    # property shape can bear several, e.g. datatype + minInclusive) — that per-
    # constraint tally is the "constraints checked" figure surfaced on the trace.
    for prop_shape in full.objects(predicate=SH.property):
        path = next(full.objects(prop_shape, SH.path), None)
        if path is None:
            continue
        n_constraints = sum(1 for pred in full.predicates(prop_shape) if str(pred) in _PROPERTY_CONSTRAINT_PREDICATES)
        if n_constraints:
            constrained.add(str(path))
            constraint_count += n_constraints
            kept_prop_shapes.add(prop_shape)
            ref = shape_rules.get(prop_shape)
            for owner in full.subjects(SH.property, prop_shape):
                constrained_shapes.add(str(owner))
                ref = ref or shape_rules.get(owner)
            if ref is not None:
                rule_paths.setdefault(ref, set()).add(str(path))

    if not constrained:
        return _EMPTY

    # Build the PRUNED graph: every triple of each constrained node shape EXCEPT
    # its sh:property links to dropped property shapes, plus the full subtree of
    # each KEPT property shape. This is what pyshacl evaluates.
    pruned = Graph()
    for prefix, ns in full.namespaces():
        pruned.bind(prefix, ns)
    # Copy node-shape scaffolding (type, targetClass, etc.) and re-link only kept
    # property shapes. Iterate node shapes that own >=1 kept property shape.
    owners_of_kept: set = set()
    for ps in kept_prop_shapes:
        for owner in full.subjects(SH.property, ps):
            owners_of_kept.add(owner)

    subtree: set = set()
    for owner in owners_of_kept:
        for p, o in full.predicate_objects(owner):
            if p in _ROW_UNCHECKABLE:
                continue
            if p == SH.property:
                # keep only the sh:property links to KEPT property shapes
                if o in kept_prop_shapes:
                    pruned.add((owner, p, o))
            else:
                pruned.add((owner, p, o))
                # Node-level constraint predicates (sh:or / sh:and / sh:xone /
                # sh:not / sh:sparql / sh:ignoredProperties) point at a bnode that
                # roots a further subtree (an rdf:List, a nested shape, a SPARQL
                # node). Copying only the owner->bnode triple leaves that bnode
                # dangling, so pyshacl errors or silently drops the constraint.
                # Carry the full bnode subtree, exactly as we do for property shapes.
                if isinstance(o, BNode):
                    _collect_bnode_subtree(full, o, subtree)
    # Copy each kept property shape's full (bnode) subtree.
    for ps in kept_prop_shapes:
        _collect_bnode_subtree(full, ps, subtree)
    for t in subtree:
        # sh:class / sh:nodeKind on a kept shape itself would fail every correct
        # row (see _ROW_UNCHECKABLE), so they go even when the shape stays for
        # its other constraints.
        if t[1] in _ROW_UNCHECKABLE and (t[0] in kept_prop_shapes or t[0] in owners_of_kept):
            continue
        pruned.add(t)
    # Preserve any rdf:type NodeShape on owners even if it wasn't caught above.
    for owner in owners_of_kept:
        pruned.add((owner, RDF.type, SH.NodeShape))

    return ParsedShapes(
        graph=pruned,
        constrained_property_uris=frozenset(constrained),
        shape_count=len(constrained_shapes),
        constraint_count=constraint_count,
        shape_rules=shape_rules,
        rules=tuple(sorted(rule_paths, key=rule_sort_key)),
        rule_paths={ref: frozenset(paths) for ref, paths in rule_paths.items()},
    )


def _type_simple_literals(full: Graph) -> None:
    """Give the plain literals that ``sh:in`` and ``sh:hasValue`` compare against the type ``xsd:string``.

    RDF 1.1 makes ``"x"`` and ``"x"^^xsd:string`` the same term, but rdflib keeps
    them apart (``Literal("x") == Literal("x", datatype=XSD.string)`` is False) and
    pyshacl compares ``sh:in`` members and ``sh:hasValue`` with ``==``. The data
    side types every string as ``xsd:string`` (a Tier-3 graph value that Neptune
    returns with no datatype, a result row value), so a hand-written
    ``sh:in ( "pending" )`` or ``sh:hasValue "x"`` would never match. Only these
    two components are rewritten: other plain literals (``sh:pattern``,
    ``sh:languageIn`` members, messages) keep the form pyshacl expects.
    """
    plain = [(s, o) for s, o in full.subject_objects(SH.hasValue) if _is_simple_literal(o)]
    for s, o in plain:
        full.remove((s, SH.hasValue, o))
        full.add((s, SH.hasValue, Literal(str(o), datatype=XSD.string)))
    for head in list(full.objects(predicate=SH["in"])):
        node: Node | None = head
        seen: set[Node] = set()
        while node is not None and node != RDF.nil and node not in seen:
            seen.add(node)
            member = next(full.objects(node, RDF.first), None)
            if _is_simple_literal(member):
                full.remove((node, RDF.first, member))
                full.add((node, RDF.first, Literal(str(member), datatype=XSD.string)))
            node = next(full.objects(node, RDF.rest), None)


def _is_simple_literal(term: object) -> bool:
    return isinstance(term, Literal) and term.datatype is None and not term.language


def value_rule_checks_anything(ttl: str) -> bool:
    """Whether serve evaluates at least one component of a value rule's compiled Turtle.

    True only when a property shape with a ``sh:path`` carries a component
    serve checks on query results (:data:`_PROPERTY_CONSTRAINT_PREDICATES`).
    A bare ``sh:targetClass`` shape, or a property shape holding only
    components serve drops, checks nothing.
    """
    if not ttl.strip():
        return False
    g = Graph().parse(data=ttl, format="turtle")
    return any(
        next(g.objects(ps, SH.path), None) is not None
        and {str(p) for p in g.predicates(ps)} & _PROPERTY_CONSTRAINT_PREDICATES
        for ps in g.objects(None, SH.property)
    )


def has_rule_constructs(ttl: str) -> bool:
    """Whether Turtle holds a ``sh:sparql`` or ``sh:rule`` (serve skips a rules artifact without one)."""
    if not ttl.strip():
        return False
    g = Graph().parse(data=ttl, format="turtle")
    return any(True for _ in g.triples((None, SH.sparql, None))) or any(True for _ in g.triples((None, SH.rule, None)))


def _parse_rules(shapes_ttl: str) -> ParsedShapes:
    """Parse a SHACL-AF *rules* turtle graph for the rules plugin.

    A rules artifact carries SHACL-AF constructs that require pyshacl
    ``advanced=True``: ``sh:rule`` (Triple/SPARQL inference rules) and/or
    ``sh:sparql`` (SPARQL-based constraints, which the producer emits for
    temporal/cross-field checks). Either makes the graph non-empty. Unlike
    ``_parse_and_index`` (which keeps only property-VALUE constraint shapes), the
    rules graph is handed to pyshacl WHOLE; ``constrained_property_uris`` is a
    non-empty sentinel so ``is_empty`` is False, and it is never used as a column
    gate in advanced mode. Returns the empty sentinel when neither construct
    exists.

    A missing ``sh:prefixes`` on an ``sh:sparql`` node is repaired here
    (:func:`coa_common.shacl.safety.ensure_query_prefixes`) so a prefixed ``sh:select`` term resolves
    under pyshacl's SPARQL parser instead of raising ``Unknown namespace prefix``.
    """
    full = Graph()
    full.parse(data=shapes_ttl, format="turtle")
    ensure_query_prefixes(full)
    screen_shapes_graph(full)
    _type_simple_literals(full)
    shape_rules = rule_refs_by_shape(full)

    def _present(pred) -> bool:
        return (
            next(full.subjects(predicate=pred), None) is not None
            or next(full.objects(predicate=pred), None) is not None
        )

    has_af = _present(SH.rule) or _present(SH.sparql)
    if not has_af:
        return _EMPTY

    # "rules checked" = the number of SHACL-AF rule constructs (each sh:sparql
    # constraint + each sh:rule) the graph carries.
    rule_count = sum(1 for _ in full.objects(predicate=SH.sparql)) + sum(1 for _ in full.objects(predicate=SH.rule))

    # "shapes evaluated" = distinct NodeShapes that actually carry a rule
    # construct. Counting DISTINCT rule-bearing shapes avoids the last-writer-wins
    # collapse a targetClass→shape map would introduce and includes rule-bearing
    # shapes with no sh:targetClass.
    rule_shapes: set[str] = set()
    for pred in (SH.sparql, SH.rule):
        for owner in full.subjects(predicate=pred):
            rule_shapes.add(str(owner))

    # A sentinel single-element set so ``is_empty`` (which is False here) reports a
    # non-empty, rules-present graph; the value is never used as a column gate in
    # advanced mode.
    # Each check (the object of sh:sparql / sh:rule) carries its own rule's mark.
    marked = {
        ref
        for pred in (SH.sparql, SH.rule)
        for check in full.objects(predicate=pred)
        if (ref := shape_rules.get(check))
    }
    return ParsedShapes(
        graph=full,
        constrained_property_uris=frozenset({"urn:coa:shacl-rules"}),
        shape_count=len(rule_shapes),
        rule_count=rule_count,
        shape_rules=shape_rules,
        rules=tuple(sorted(marked, key=rule_sort_key)),
    )


class S3ConstraintsTtlSource:
    """MVP ``ShapeSource``: load the published compiled-SHACL turtle from S3.

    ``artifact_reader`` is an injected callable that fetches the raw turtle text
    for ``(namespace, ontology_version)`` and returns ``None`` when no shapes
    artifact exists (namespaces with no constraints). Keeping the fetch behind a
    callable keeps this class free of a hard boto3 dependency and trivially
    unit-testable, and lets the caller reuse the existing artifact-S3 client.

    ``parser`` selects how the raw turtle is turned into ``ParsedShapes``:
    ``_parse_and_index`` (default) for property-VALUE constraints, or
    ``_parse_rules`` for a SHACL-AF rules artifact.
    """

    def __init__(
        self,
        artifact_reader: Callable[[str, str], str | None],
        *,
        ttl_s: float = _SHAPES_TTL_S,
        max_size: int = _SHAPES_MAX_NAMESPACES,
        parser: Callable[[str], ParsedShapes] = _parse_and_index,
    ) -> None:
        """Store the injected artifact reader + parser and build the TTL/LRU shapes cache."""
        self._read = artifact_reader
        self._parser = parser
        self._cache: TtlLruCache[tuple[str, str], ParsedShapes] = TtlLruCache(ttl_s=ttl_s, max_size=max_size)

    def load(self, namespace: str, ontology_version: str) -> ParsedShapes:
        """Return the parsed shapes for (namespace, version), fetching + caching on a miss.

        Returns an empty ``ParsedShapes`` when no artifact exists, and a
        ``load_error`` one when it can't be read or parsed (not cached, so the next
        query retries and a corrected republish is picked up).
        """
        key = (namespace, ontology_version)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        try:
            shapes_ttl = self._read(namespace, ontology_version)
        except Exception as e:  # service boundary: never fail the query on a load error
            logger.warning(
                "shacl_shape_source_read_failed",
                namespace=namespace,
                ontology_version=ontology_version,
                error=type(e).__name__,
            )
            # Do NOT cache a transient failure; retry on the next query.
            return _LOAD_ERROR

        if not shapes_ttl or not shapes_ttl.strip():
            self._cache.set(key, _EMPTY)  # cache the "no shapes" answer -- it is stable per version
            return _EMPTY

        try:
            parsed = self._parser(shapes_ttl)
        except Exception as e:  # malformed artifact: no-op rather than break serving
            logger.warning(
                "shacl_shape_parse_failed",
                namespace=namespace,
                ontology_version=ontology_version,
                error=type(e).__name__,
            )
            # Do NOT cache a parse FAILURE: a malformed artifact is more like a
            # transient bad-publish than a stable "no shapes" answer, so a
            # corrected republish is picked up on the next query rather than
            # after the TTL. (Legitimate empty text IS cached above.)
            return _LOAD_ERROR

        self._cache.set(key, parsed)
        return parsed
