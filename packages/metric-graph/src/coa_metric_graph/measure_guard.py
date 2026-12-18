# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The measure guard profile: admit exactly the registered measure shapes, checked on parsed algebra.

The registered shape comes from the measure catalog and source policy (MeasureSpec), never from the query text. A
query outside the profile refuses final_query_shape; scope violations keep graph_scope and predicate_scope.
"""

from __future__ import annotations

import re
from typing import cast

from pyparsing import ParseBaseException, ParseResults
from rdflib import URIRef, Variable
from rdflib.plugins.sparql.algebra import translateGroupGraphPattern
from rdflib.plugins.sparql.parserutils import CompValue

from coa_metric_graph.guard import (
    filter_units,
    member_bound_by_triples,
    node_items,
    number_parameters,
    pattern_parts,
    profile_roles,
    typed_comparison,
)
from coa_metric_graph.measure_compiler import (
    cell_names,
    cells,
    dimension_line,
    grouped_limit,
    is_flat,
    is_simple,
    nullable_dimension,
    or_group,
    path_lines,
    render_simple,
)
from coa_metric_graph.measure_filters import is_comparison, term_node
from coa_metric_graph.measure_models import MeasureSpec, dimension_triples, filter_triples, path_triples
from coa_metric_graph.models import AdmissionError, Source
from coa_metric_graph.sparql_parsing import parse_query, parse_update, query_algebra

MEMBER = Variable("member")
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
AS_OF = Variable("asOf")
OUTER_NODES = {
    "SelectQuery", "Slice", "Project", "Extend", "AggregateJoin", "Group", "Graph", "Filter", "BGP",
    "Aggregate_Sum", "Aggregate_Count", "Aggregate_Min", "Aggregate_Max", "Aggregate_Sample",
    "Builtin_IF", "Builtin_isIRI", "Builtin_isNUMERIC", "Builtin_DATATYPE", "Builtin_REGEX", "Builtin_STR",
    "Builtin_EXISTS", "Builtin_NOTEXISTS", "Builtin_isLITERAL", "UnaryNot", "Builtin_COALESCE", "Builtin_CONCAT",
    "Function",
    "Builtin_STRLEN", "Builtin_REPLACE",
    "RelationalExpression", "ConditionalAndExpression", "ConditionalOrExpression", "OrderBy", "OrderCondition",
    "Union", "Join", "ToMultiSet",
}  # fmt: skip
EXISTS_NODES = {"Filter", "BGP", "Join", "ToMultiSet", "values", "RelationalExpression", "ConditionalAndExpression",
                "Builtin_isNUMERIC"}  # fmt: skip
IGNORED_KEYS = {"_vars", "res"}
ANCHOR = "anchor"  # the tag of the one leading anchor subquery's atoms
ANCHOR_NODES = {"Join", "ToMultiSet", "Distinct"}  # operators an anchor subquery adds (Union too for an OR group)
COUNT_NODES = {"LeftJoin", "TrueFilter", "ToMultiSet"}  # operators a count threshold's OPTIONAL helper adds
COUNT_HELPER = "count-helper"  # the tag of a count threshold's helper subquery
GROUPED_SIDES = 3  # a grouped form's Graph blocks: the grouped side and its two totals


def profile_refusal(message: str) -> AdmissionError:
    """A query outside the measure profile: final_query_shape."""
    return AdmissionError("guard", "final_query_shape", message)


def normalized(value: object, ignored: frozenset[str] = frozenset()) -> object:
    """A comparable form of algebra, ignoring generated result variables (and the ``ignored`` keys)."""
    if isinstance(value, CompValue):
        items = sorted(
            (key, normalized(item, ignored))
            for key, item in node_items(value).items()
            if key not in IGNORED_KEYS and key not in ignored
        )
        return (value.name, tuple(items))
    if isinstance(value, (list, tuple)):
        return tuple(normalized(item, ignored) for item in value)
    return value


def compiled_nodes(value: object, allowed: set[str]) -> list[CompValue]:
    """Every algebra node outside EXISTS bodies, each on the allowlist."""
    found: list[CompValue] = []
    if isinstance(value, CompValue):
        if value.name not in allowed:
            raise profile_refusal(f"Operation {value.name} is outside the measure profile")
        found.append(value)
        for key, item in node_items(value).items():
            if key != "_vars" and not (value.name in NESTED and key == "graph"):
                found.extend(compiled_nodes(item, allowed))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(compiled_nodes(item, allowed))
    return found


def child(node: object, name: str) -> CompValue:
    """Follow p to the next node, which must be the expected operator."""
    nxt = node_items(cast(CompValue, node)).get("p")
    if not isinstance(nxt, CompValue) or nxt.name != name:
        raise profile_refusal(f"Expected {name} in the registered measure shape")
    return nxt


def trusted_triples(triples: object, source: Source) -> list[tuple[object, ...]]:
    """Return triples whose predicates are all constant IRIs (no variable or path predicate)."""
    result = [tuple(triple) for triple in cast(list[tuple[object, ...]], triples or [])]
    if any(not isinstance(triple[1], URIRef) for triple in result):
        raise AdmissionError("guard", "predicate_scope", "An emitted predicate is not a constant IRI")
    return result


def conjuncts(expr: object) -> list[object]:
    """The flattened conjunction of a filter expression."""
    if expr is None:
        return []
    if isinstance(expr, CompValue) and expr.name == "ConditionalAndExpression":
        data = node_items(expr)
        return conjuncts(data.get("expr")) + [
            unit for item in cast(list[object], data["other"]) for unit in conjuncts(item)
        ]
    return [expr]


def is_exists(unit: object) -> bool:
    """Whether a filter unit is one EXISTS, or a count threshold's unit (which stands where its EXISTS would)."""
    return isinstance(unit, CompValue) and unit.name == "Builtin_EXISTS" or is_count(unit)


def is_count(unit: object) -> bool:
    """A count unit: ``COALESCE(?n, 0) op k``, or two of them as ``!(... || ...)`` (between)."""
    if not isinstance(unit, CompValue):
        return False
    if unit.name == "UnaryNot":
        parts = disjuncts(node_items(unit).get("expr"))
        return len(parts) > 1 and all(is_count_test(part) for part in parts)
    return is_count_test(unit)


def is_count_test(unit: object) -> bool:
    """``COALESCE(?n, 0) op k``."""
    left = node_items(unit).get("expr") if isinstance(unit, CompValue) and unit.name == "RelationalExpression" else None
    return isinstance(left, CompValue) and left.name == "Builtin_COALESCE"


def disjuncts(expr: object) -> list[object]:
    """The flattened disjunction of a filter expression."""
    if isinstance(expr, CompValue) and expr.name == "ConditionalOrExpression":
        data = node_items(expr)
        return disjuncts(data.get("expr")) + [
            unit for item in cast(list[object], data["other"]) for unit in disjuncts(item)
        ]
    return [expr]


SegmentBody = tuple[str, CompValue]


def split_filters(expr: object, anchored: bool = False) -> tuple[list[SegmentBody], list[object]]:
    """The EXISTS segments, tagged "or-segment" inside the one flat OR group, and the other conjuncts."""
    return split_units(conjuncts(expr), anchored)


def split_units(units: list[object], anchored: bool = False) -> tuple[list[SegmentBody], list[object]]:
    """``split_filters`` over the conjuncts of one or more FILTERs of the same pattern.

    Tags carry the structure, so two queries match only with the same grouping: "segment" / "not-segment" at the
    top AND level; inside the k-th OR, "or{k}-segment" for a segment and "or{k}-and{j}-[not-]segment" for the
    members of its j-th AND group. An exclusion needs an included item on its own AND level; an anchor joined on
    ?member (``anchored``) is one at the top level.
    """
    bodies: list[SegmentBody] = []
    others: list[object] = []
    ors = 0
    for unit in units:
        parts = disjuncts(unit)
        if is_exists(unit):
            bodies.append(("segment", cast(CompValue, unit)))
        elif is_not_exists(unit):
            bodies.append(("not-segment", cast(CompValue, unit)))  # an excluded segment
        elif len(parts) > 1 and any(is_exists(part) or and_group(part) for part in parts):
            bodies.extend(or_bodies(parts, ors))
            ors += 1
        else:
            others.append(unit)
    tags = [tag for tag, _ in bodies]
    if "not-segment" in tags and not anchored and not any(tag == "segment" or tag.startswith("or") for tag in tags):
        raise profile_refusal("An excluded segment needs an included segment beside it, inside AND")
    return bodies, others


def is_not_exists(unit: object) -> bool:
    """Whether a filter unit is one NOT EXISTS, or an excluded count unit ``!(unit)``."""
    if isinstance(unit, CompValue) and unit.name == "UnaryNot" and not is_count(unit):
        return is_count(node_items(unit).get("expr"))
    return isinstance(unit, CompValue) and unit.name == "Builtin_NOTEXISTS"


def and_group(part: object) -> list[object] | None:
    """A bracketed AND group inside an OR: its conjuncts, each EXISTS or NOT EXISTS; else None."""
    units = conjuncts(part)
    if len(units) > 1 and all(is_exists(unit) or is_not_exists(unit) for unit in units):
        return units
    return None


def or_bodies(parts: list[object], ors: int) -> list[SegmentBody]:
    """The k-th OR's segments and AND groups, tagged by their place (split_units)."""
    bodies: list[SegmentBody] = []
    for j, part in enumerate(parts):
        units = and_group(part)
        if is_exists(part):
            bodies.append((f"or{ors}-segment", cast(CompValue, part)))
        elif units is not None:
            level = [(f"or{ors}-and{j}-" + ("not-" if is_not_exists(u) else "") + "segment", u) for u in units]
            if all(tag.endswith("not-segment") for tag, _ in level):
                raise profile_refusal("An excluded segment needs an included segment beside it, inside AND")
            bodies.extend((tag, cast(CompValue, unit)) for tag, unit in level)
        else:
            raise profile_refusal("An OR group may hold only EXISTS segments")
    return bodies


SEGMENT_TAG = re.compile(r"(or\d+-(and\d+-)?)?(not-)?segment|anchor|count-helper")


def exists_bodies(expr: object, anchored: bool = False) -> list[SegmentBody]:
    """A filter under the measure path is exactly a conjunction of EXISTS segments (no NOT EXISTS, no other test)."""
    bodies, others = split_filters(expr, anchored)
    if others:
        raise profile_refusal("Only FILTER EXISTS segments may filter a measure pattern")
    return bodies


def walk_exists(value: object) -> list[CompValue]:
    """Every node of a translated EXISTS body, each on the segment allowlist."""
    found: list[CompValue] = []
    if isinstance(value, CompValue):
        if value.name not in EXISTS_NODES:
            raise profile_refusal(f"Operation {value.name} is not allowed in a segment")
        found.append(value)
        for key, item in node_items(value).items():
            if key != "_vars":
                found.extend(walk_exists(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(walk_exists(item))
    return found


def value_pairs(node: CompValue) -> tuple[tuple[object, object], ...]:
    """A VALUES block as (variable, term) pairs ordered by term, so renamed variables still compare."""
    rows = cast(list[dict[Variable, object]], node_items(node).get("res") or [])
    return tuple(sorted(((var, val) for row in rows for var, val in row.items()), key=lambda pair: str(pair[1])))


SEGMENT_PARTS = {"InlineData", "TriplesBlock", "Filter"}
NESTED = {"Builtin_EXISTS", "Builtin_NOTEXISTS"}


def has_nested_exists(value: object) -> bool:
    """Whether a raw filter expression contains EXISTS or NOT EXISTS anywhere."""
    if isinstance(value, CompValue):
        return value.name in NESTED or any(
            has_nested_exists(item) for key, item in node_items(value).items() if key != "_vars"
        )
    if isinstance(value, (list, tuple)):
        return any(has_nested_exists(item) for item in value)
    return False


def raw_segment(graph: object) -> None:
    """Check an untranslated segment: fixed-term triples, legacy parameter VALUES and filters, never nested EXISTS."""
    parts = node_items(graph).get("part") if isinstance(graph, CompValue) else None
    if not isinstance(graph, CompValue) or graph.name != "GroupGraphPatternSub" or not isinstance(parts, list):
        raise profile_refusal("A segment must be a plain group graph pattern")
    for part in parts:
        if not isinstance(part, CompValue) or part.name not in SEGMENT_PARTS:
            raise profile_refusal("A segment may hold only triples, parameter VALUES and filters")
        if part.name == "Filter" and has_nested_exists(node_items(part).get("expr")):
            raise profile_refusal("Segments must not nest EXISTS or NOT EXISTS")


def pristine_segments(value: object) -> None:
    """Walk a fresh, untranslated parse: RDFLib's translation mutates EXISTS bodies and can drop their filters."""
    if isinstance(value, CompValue):
        if value.name in NESTED:  # EXISTS, or NOT EXISTS for an excluded segment
            raw_segment(node_items(value).get("graph"))
            return
        for key, item in node_items(value).items():
            if key != "_vars":
                pristine_segments(item)
    elif isinstance(value, (list, tuple, ParseResults)):
        for item in value:
            pristine_segments(item)


def expression_variables(value: object) -> set[Variable]:
    """Every variable an expression mentions."""
    if isinstance(value, Variable):
        return {value}
    if isinstance(value, CompValue):
        return {var for key, item in node_items(value).items() if key != "_vars" for var in expression_variables(item)}
    if isinstance(value, (list, tuple)):
        return {var for item in value for var in expression_variables(item)}
    return set()


def own_filters(filters: list[object], bound: set[Variable]) -> None:
    """A segment filter may use only variables its own triples or VALUES bind."""
    if any(not expression_variables(expr) <= bound for expr in filters):
        raise profile_refusal("A segment filter must use only the segment's own variables")


def segment_atoms(body: CompValue, outer: set[Variable], source: Source) -> list[tuple[object, ...]]:
    """Check typed inline or legacy-bound terms; exact reference atoms still bind each requested segment.

    A count unit is its comparison (an excluded one without its ``!``), bound to its helper by the shared renaming.
    """
    if body.name not in NESTED:
        return [("count", normalized(body if is_count(body) else node_items(body).get("expr")))]
    # translateExists assigns the translated body as an attribute; the mapping item is the (mutated) parse tree.
    translated = getattr(body, "graph", None)
    if not isinstance(translated, CompValue):
        raise profile_refusal("A segment must be a graph pattern")
    algebra = translateGroupGraphPattern(translated) if translated.name == "GroupGraphPatternSub" else translated
    return body_atoms(algebra, outer, source)


def body_atoms(algebra: CompValue, outer: set[Variable], source: Source) -> list[tuple[object, ...]]:
    """The authoring rules over one translated segment body: an EXISTS body, or the anchor subquery's WHERE."""
    nodes = walk_exists(algebra)
    pattern: object = algebra
    filters: list[object] = []
    while isinstance(pattern, CompValue) and pattern.name == "Filter":
        filters.append(node_items(pattern).get("expr"))
        pattern = node_items(pattern).get("p")
    triples, parameters = pattern_parts(pattern)
    trusted_triples(triples, source)
    member_bound_by_triples(triples, parameters)
    profile_roles(triples, parameters)
    numbers = number_parameters(nodes)
    for expr in filters:
        for unit in filter_units(expr):
            typed_comparison(unit, numbers)
    inner = {term for triple in triples for term in triple if isinstance(term, Variable)} | parameters
    own_filters(filters, inner)
    if inner & outer != {MEMBER}:
        raise profile_refusal("A segment must share exactly ?member with the measure path")
    values = [value_pairs(node) for node in nodes if node.name == "values"]
    return (
        [("triple", *triple) for triple in triples]
        + [("values", value) for value in values]
        + [("filter", normalized(expr)) for expr in filters]
    )


def peel_counts(pattern: object) -> tuple[object, list[CompValue]]:
    """A side's count helpers (each an OPTIONAL subquery LEFT JOINed last, in order) and the pattern under them."""
    helpers: list[CompValue] = []
    while isinstance(pattern, CompValue) and pattern.name == "LeftJoin" and is_subselect(node_items(pattern).get("p2")):
        data = node_items(pattern)
        if getattr(data.get("expr"), "name", None) != "TrueFilter":
            raise profile_refusal("A count helper is a plain OPTIONAL")
        helpers.insert(0, cast(CompValue, data.get("p2")))
        pattern = data.get("p1")
    return pattern, helpers


def helper_atoms(helpers: list[CompValue], outer: set[Variable], source: Source) -> list[tuple[object, ...]]:
    """Each count helper shares only ?member with the side; its WHERE passes the segment authoring rules."""
    return [helper_atom(node, outer, source) for node in helpers]


def helper_atom(node: CompValue, outer: set[Variable], source: Source) -> tuple[object, ...]:
    """A count helper's atoms: its shape with its triples left out (rdflib reorders them), then those triples."""
    if expression_variables(node) & outer != {MEMBER}:
        raise profile_refusal("A count helper must share exactly ?member with the measure path")
    inner: object = node
    while isinstance(inner, CompValue) and inner.name != "Group":
        inner = node_items(inner).get("p")
    pattern = node_items(inner).get("p") if isinstance(inner, CompValue) else None
    if not isinstance(pattern, CompValue):
        raise profile_refusal("A count helper must group a segment body")
    return (COUNT_HELPER, ("shape", normalized(node, frozenset({"triples"}))), *body_atoms(pattern, outer, source))


def helper_subqueries(value: object) -> list[CompValue]:
    """Every count helper in the query: the subquery side of a LEFT JOIN."""
    found: list[CompValue] = []
    if isinstance(value, CompValue):
        data = node_items(value)
        if value.name == "LeftJoin" and is_subselect(data.get("p2")):
            found.append(cast(CompValue, data.get("p2")))
        for key, item in data.items():
            if key != "_vars":
                found.extend(helper_subqueries(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(helper_subqueries(item))
    return found


def outer_aliases(value: object, helpers: list[CompValue]) -> set[Variable]:
    """Every value the query binds with AS outside its count helpers."""
    if any(value is helper for helper in helpers):
        return set()
    found: set[Variable] = set()
    if isinstance(value, CompValue):
        data = node_items(value)
        if value.name == "Extend" and isinstance(data.get("var"), Variable):
            found.add(cast(Variable, data.get("var")))
        for key, item in data.items():
            if key != "_vars":
                found |= outer_aliases(item, helpers)
    elif isinstance(value, (list, tuple)):
        for item in value:
            found |= outer_aliases(item, helpers)
    return found


def projected(helper: CompValue) -> list[Variable]:
    """The variables a count helper's SELECT projects; none unless a plain Project, which later checks refuse."""
    inner = node_items(helper).get("p")
    if not isinstance(inner, CompValue) or inner.name != "Project":
        return []
    return cast(list[Variable], node_items(inner).get("PV") or [])


def check_helper_names(algebra: CompValue) -> None:
    """A count helper's variables never name a value the query binds outside it."""
    helpers = helper_subqueries(algebra)
    named = {var for helper in helpers for var in projected(helper)} - {MEMBER}
    if named & outer_aliases(algebra, helpers):
        raise profile_refusal("A count helper's variable must not name an outer value")


def is_subselect(node: object) -> bool:
    """Whether a pattern node is a subquery (a ToMultiSet over a SELECT), not a parameter VALUES block."""
    inner = node_items(node).get("p") if isinstance(node, CompValue) and node.name == "ToMultiSet" else None
    return isinstance(inner, CompValue) and inner.name != "values"


def peel_anchor(pattern: object) -> tuple[CompValue | None, object]:
    """The one leading subquery of a side's pattern (its leftmost join operand) and the pattern without it."""
    if not isinstance(pattern, CompValue) or pattern.name != "Join":
        return None, pattern
    left, right = node_items(pattern).get("p1"), node_items(pattern).get("p2")
    if is_subselect(left):
        return cast(CompValue, left), right
    anchor, rest = peel_anchor(left)
    if anchor is None:
        return None, pattern
    return anchor, CompValue("Join", p1=rest, p2=right, lazy=False)


def anchor_atoms(node: CompValue, outer: set[Variable], source: Source) -> tuple[object, ...]:
    """The anchor: SELECT DISTINCT ?member over one segment body, or a UNION of them for an OR group.

    Each body passes the authoring rules of an EXISTS segment and shares only ?member with the measure path.
    """
    project = child(child(node, "Distinct"), "Project")
    if node_items(project).get("PV") != [MEMBER]:
        raise profile_refusal("The anchor must project DISTINCT ?member only")
    body = node_items(project).get("p")
    if not isinstance(body, CompValue):
        raise profile_refusal("The anchor must hold a segment body")
    return (ANCHOR, *((ANCHOR, *body_atoms(branch, outer, source)) for branch in union_branches(body)))


def union_branches(node: CompValue) -> list[CompValue]:
    """The operands of a (left-nested) UNION, or the node itself; every operand must be a pattern node."""
    if node.name != "Union":
        return [node]
    found: list[CompValue] = []
    for side in (node_items(node).get("p1"), node_items(node).get("p2")):
        if not isinstance(side, CompValue):
            raise profile_refusal("An anchor branch must hold a segment body")
        found.extend(union_branches(side))
    return found


def expected_anchor(spec: MeasureSpec, source: Source) -> list[tuple[object, ...]]:
    """The anchor atoms of the spec's own rendering of its anchor (none when it has no anchor)."""
    if not spec.anchor_text:
        return []
    query = f"SELECT ?member WHERE {{ GRAPH {URIRef(source.graph).n3()} {{ {spec.anchor_text} }} }}"
    node: CompValue = query_algebra(query)
    while node.name != "Graph":
        node = cast(CompValue, node_items(node)["p"])
    anchor = node_items(node).get("p")
    if not is_subselect(anchor):
        raise profile_refusal("The registered anchor is not a subquery")
    return [anchor_atoms(cast(CompValue, anchor), {MEMBER}, source)]


def check_anchor_legal(spec: MeasureSpec) -> None:
    """The spec's anchor is one the compiler may choose: it narrows the answer's members, never widens them.

    An anchor is a set every answer member is in: an AND-ed, included condition (one, outside the caller's OR group),
    or the OR group as a whole (each branch included). An excluded or count condition, a part of the OR group, or an
    anchor beside bracketed segment groups would drop members the read must count.
    """
    anchor = spec.anchor
    if not anchor:
        if spec.anchor_text:
            raise profile_refusal("The anchor text has no anchored condition")
        return
    group = or_group(spec)
    whole_group = group > 0 and anchor == tuple(range(group))
    one_outside = len(anchor) == 1 and anchor[0] >= group
    if (
        spec.segment_groups
        or not spec.anchor_text
        or any(index in spec.excluded or index in spec.counts for index in anchor)
        or not (whole_group or one_outside)
        or any(not 0 <= index < spec.segments for index in anchor)
    ):
        raise profile_refusal("The anchor is not a condition every member satisfies")


def check_anchor(spec: MeasureSpec, atoms: list[tuple[object, ...]], source: Source) -> None:
    """The pattern holds exactly the anchor the spec registers (or none), up to renaming of its own helpers."""
    check_anchor_legal(spec)
    found = [atom for atom in atoms if atom[:1] == (ANCHOR,)]
    expected = expected_anchor(spec, source)
    if len(found) != len(expected) or (expected and equivalent(expected, found, {}) is None):
        raise profile_refusal("The anchor differs from the registered anchor")


def exists_count(spec: MeasureSpec) -> int:
    """The EXISTS segments a side carries: every requested one but those the anchor joins in their place."""
    return spec.segments - len(spec.anchor)


def union_count(spec: MeasureSpec) -> int:
    """The UNION nodes a grouped form holds: its own, plus an OR anchor's (branches - 1) on each side."""
    return 1 + GROUPED_SIDES * max(len(spec.anchor) - 1, 0)


def anchored(spec: MeasureSpec, nodes: set[str]) -> set[str]:
    """The operator allowlist, plus what the spec's anchor subquery and count helpers need."""
    nodes = nodes | (COUNT_NODES if spec.counts else set())
    if not spec.anchor_text:
        return nodes
    return nodes | ANCHOR_NODES | ({"Union"} if len(spec.anchor) > 1 else set())


PINNED_PATTERN = (
    "?member <urn:coa:fact> ?f . ?f <urn:coa:value> ?v . ?f <urn:coa:key> ?k . ?member <urn:coa:dim> ?d . "
    "?f <urn:coa:asof> ?asOf"
)


def group_clause(grouped: bool, group: str) -> tuple[str, str]:
    """The projected group variable and GROUP BY clause of a registered cell text."""
    return (f"?{group} ", f" GROUP BY ?{group}") if grouped else ("", "")


def pinned_aggregates(spec: MeasureSpec, grouped: bool = False, group: str = "d") -> object:
    """The registered aggregate list for the spec, parsed from the registry's cell text."""
    head, tail = group_clause(grouped, group)
    pattern = PINNED_PATTERN
    query = f"SELECT {head}{cells(spec)} WHERE {{ {pattern} }}{tail}"
    algebra = query_algebra(query)
    node: CompValue = algebra
    while node.name != "AggregateJoin":
        node = cast(CompValue, node_items(node)["p"])
    return normalized(node_items(node)["A"])


def projection_names(spec: MeasureSpec) -> list[Variable]:
    """The registered projection variables for the spec."""
    algebra = query_algebra(f"SELECT {cells(spec)} WHERE {{ ?member <urn:coa:fact> ?f }}")
    return cast(list[Variable], node_items(algebra)["PV"])


def fact_variable(spec: MeasureSpec) -> Variable:
    """?f on a fact path, or ?member for a measure on the member's own dataset."""
    return Variable("f") if spec.measure.fact_path else MEMBER


def expected_path(spec: MeasureSpec) -> set[tuple[object, ...]]:
    """The registered fact-grain path triples for the spec: the path, its fixed filters and the time triple."""
    item = spec.measure
    fact = fact_variable(spec)
    triples: set[tuple[object, ...]] = {
        (Variable(s), URIRef(p), Variable(o)) for s, p, o in path_triples(item.fact_path)
    }
    if spec.member_class is not None:  # the entity's typed instances
        triples.add((MEMBER, URIRef(RDF_TYPE), URIRef(spec.member_class)))
    if item.value is not None:
        triples.add((fact, URIRef(item.value), Variable("v")))
    if item.key is not None:
        triples.add((fact, URIRef(item.key), Variable("k")))
    compared = 0
    for index, entry in enumerate(spec.path_filters):
        hops, holder = filter_triples(entry, "member" if entry.subject == "member" else "f", index)
        triples.update((Variable(s), URIRef(p), Variable(o)) for s, p, o in hops)
        owner = Variable(holder)
        if is_comparison(entry):
            triples.add((owner, URIRef(entry.predicate), Variable(f"q{compared}")))
            compared += 1
        else:
            triples.add((owner, URIRef(entry.predicate), term_node(entry.term)))
    if spec.as_of_predicate is not None:
        triples.add((Variable("f"), URIRef(spec.as_of_predicate), AS_OF))
    elif spec.time_window is not None:
        triples.add((Variable("f"), URIRef(spec.time_window.predicate), Variable("ts")))
        triples.add((Variable("f"), URIRef(spec.time_window.predicate), Variable("tall")))
    return triples


Registered = tuple[list[tuple[object, ...]], list[tuple[object, ...]]]


def registered_extras(spec: MeasureSpec, grouped: bool = False, prefix: str = "") -> Registered:
    """The registered filter conjuncts (time range, bucket bounds) and bucket table.

    Both are parsed from the compiler's own rendering of the spec's path (renamed by a totals prefix) and dimension.
    """
    lines = path_lines(spec, prefix) + ([dimension_line(spec)] if grouped else [])
    node: CompValue = query_algebra(f"SELECT ?f WHERE {{ {' '.join(lines)} }}")
    while node.name in {"SelectQuery", "Project"}:
        node = cast(CompValue, node_items(node)["p"])
    expr = node_items(node).get("expr") if node.name == "Filter" else None
    pattern = node_items(node).get("p") if node.name == "Filter" else node
    return [("filter", normalized(unit)) for unit in conjuncts(expr)], path_parts(pattern)[1]


def bucket_rows(node: object) -> tuple[object, ...]:
    """A VALUES table as rows of (variable, term) pairs, rows ordered by their terms, so renamed sides compare."""
    rows = cast(list[dict[Variable, object]], node_items(cast(CompValue, node)).get("res") or [])
    pairs = [tuple(sorted(row.items(), key=lambda pair: str(pair[0]))) for row in rows]
    return ("buckets", tuple(sorted(pairs, key=lambda row: tuple(str(term) for _, term in row))))


def path_parts(pattern: object) -> tuple[object, list[tuple[object, ...]]]:
    """The path's BGP triples, and its bucket table when the BGP is joined with exactly one VALUES block."""
    if isinstance(pattern, CompValue) and pattern.name == "Join":
        left, right = node_items(pattern).get("p1"), node_items(pattern).get("p2")
        table = node_items(right).get("p") if isinstance(right, CompValue) and right.name == "ToMultiSet" else None
        if (
            isinstance(left, CompValue)
            and left.name == "BGP"
            and isinstance(table, CompValue)
            and table.name == "values"
        ):
            return node_items(left).get("triples"), [bucket_rows(table)]
    if not isinstance(pattern, CompValue) or pattern.name != "BGP":
        raise profile_refusal("The measure path must be one basic graph pattern")
    return node_items(pattern).get("triples"), []


def cell_bindings(project: CompValue) -> tuple[dict[Variable, object], CompValue]:
    """Each projected cell is exactly one aggregate result (no expression around it), bound once."""
    node: CompValue = project
    extends: list[CompValue] = []
    while isinstance(node_items(node).get("p"), CompValue) and cast(CompValue, node_items(node)["p"]).name == "Extend":
        node = child(node, "Extend")
        extends.append(node)
    join = child(node, "AggregateJoin")
    by_result = {node_items(item).get("res"): item for item in cast(list[CompValue], node_items(join)["A"])}
    bound: dict[Variable, object] = {}
    for extend in extends:
        expr, var = node_items(extend).get("expr"), cast(Variable, node_items(extend).get("var"))
        if not isinstance(expr, Variable) or expr not in by_result or var in bound:
            raise profile_refusal("Each cell must be exactly one registered aggregate")
        bound[var] = normalized(by_result.pop(expr))
    if by_result:
        raise profile_refusal("Every aggregate must be a projected cell")
    return bound, join


def aggregates_of(project: CompValue) -> tuple[CompValue, CompValue]:
    """Follow Project/Extend* to the AggregateJoin with pinned cell bindings; return it and its Group."""
    _, join = cell_bindings(project)
    return join, child(join, "Group")


def pinned_bindings(spec: MeasureSpec, grouped: bool = False, group: str = "d") -> dict[Variable, object]:
    """The registered cell-to-aggregate bindings, parsed from the registry's cell text."""
    head, tail = group_clause(grouped, group)
    pattern = PINNED_PATTERN
    algebra = query_algebra(f"SELECT {head}{cells(spec)} WHERE {{ {pattern} }}{tail}")
    node: CompValue = algebra
    while node.name != "Project":
        node = cast(CompValue, node_items(node)["p"])
    return cell_bindings(node)[0]


def check_bindings(project: CompValue, spec: MeasureSpec, grouped: bool = False, group: str = "d") -> None:
    """Refuse cells whose aggregate bindings differ from the registry."""
    if cell_bindings(project)[0] != pinned_bindings(spec, grouped, group):
        raise profile_refusal("Cells differ from the registered measure cells")


def pattern_atoms(
    group: CompValue,
    source: Source,
    expected: set[tuple[object, ...]] | None,
    segments: int | None = None,
    reference: list[tuple[object, ...]] | None = None,
    registered: Registered | None = None,
    admitted: list[tuple[object, ...]] | None = None,
    optional: set[tuple[object, ...]] | None = None,
) -> list[tuple[object, ...]]:
    """Check Group/Graph/Filter?/BGP; the BGP (and time range) must be the registered ones when given.

    ``optional``: the side's pattern is the path LEFT JOIN exactly these triples (a nullable dimension).
    """
    graph = child(group, "Graph")
    if node_items(graph).get("term") != URIRef(source.graph):
        raise AdmissionError("guard", "graph_scope", "The query requests a different graph")
    pattern = node_items(graph).get("p")
    expr = None
    if isinstance(pattern, CompValue) and pattern.name == "Filter":
        expr, pattern = node_items(pattern).get("expr"), node_items(pattern).get("p")
    pattern, helpers = peel_counts(pattern)
    pattern, dimension = peel_optional(pattern, optional, source)
    anchor, pattern = peel_anchor(pattern)
    found, tables = path_parts(pattern)
    triples = trusted_triples(found, source) + dimension
    if expected is not None and set(triples) != expected:
        raise profile_refusal("The measure path differs from the registered fact-grain path")
    outer = {term for triple in triples for term in triple if isinstance(term, Variable)} | expression_variables(tables)
    bodies, others = split_filters(expr, anchored=anchor is not None)
    ranges: list[tuple[object, ...]] = [("filter", normalized(unit)) for unit in others]
    own = (admitted or []) if registered is None else registered[0]  # notEquals' NOT EXISTS is a registered unit
    if any((mentions(atom, MEMBER) or not expression_variables(atom) <= outer) and atom not in own for atom in ranges):
        raise profile_refusal("A path filter may use only the fact's time values and bucket bounds")
    if registered is not None and (ranges, tables) != registered:
        raise profile_refusal("The time range or bucket table differs from the registered one")
    atoms: list[tuple[object, ...]] = [("triple", *triple) for triple in triples] + ranges + tables
    if segments is not None and len(bodies) != segments:
        raise profile_refusal("Each side must carry exactly the requested segments")
    segment_part: list[tuple[object, ...]] = [(tag, *segment_atoms(body, outer, source)) for tag, body in bodies]
    segment_part += helper_atoms(helpers, outer, source)
    if reference is not None and equivalent(reference, segment_part, {}) is None:
        raise profile_refusal("The segments differ from the requested segments")
    return atoms + ([anchor_atoms(anchor, outer, source)] if anchor is not None else []) + segment_part


def peel_optional(
    pattern: object, optional: set[tuple[object, ...]] | None, source: Source
) -> tuple[object, list[tuple[object, ...]]]:
    """The pattern under its one OPTIONAL and that OPTIONAL's triples, which must be exactly ``optional``."""
    if optional is None:
        return pattern, []
    data = node_items(pattern) if isinstance(pattern, CompValue) and pattern.name == "LeftJoin" else {}
    inner, condition = data.get("p2"), data.get("expr")
    if not isinstance(inner, CompValue) or inner.name != "BGP" or getattr(condition, "name", None) != "TrueFilter":
        raise profile_refusal("A nullable dimension must be one OPTIONAL of its triples")
    triples = trusted_triples(node_items(inner).get("triples"), source)
    if set(triples) != optional or len(triples) != len(optional):
        raise profile_refusal("The OPTIONAL holds other triples than the registered dimension")
    return data.get("p1"), triples


def aggregate_chain(project: CompValue, spec: MeasureSpec, source: Source) -> list[tuple[object, ...]]:
    """The ungrouped G-A subtree: pinned aggregates, no grouping, the registered path."""
    join, group = aggregates_of(project)
    check_bindings(project, spec)
    if normalized(node_items(join)["A"]) != pinned_aggregates(spec):
        raise profile_refusal("Aggregates differ from the registered measure cells")
    if node_items(group).get("expr") is not None:
        raise profile_refusal("An ungrouped measure read must not group")
    atoms = pattern_atoms(
        group,
        source,
        expected_path(spec),
        exists_count(spec),
        reference_segments(spec, source),
        registered_extras(spec),
    )
    check_anchor(spec, atoms, source)
    return atoms


def reference_segments(spec: MeasureSpec, source: Source) -> list[tuple[object, ...]]:
    """The requested EXISTS segments' atoms, parsed from the spec's rendered segment text."""
    graph = URIRef(source.graph).n3()
    query = f"SELECT ?member WHERE {{ GRAPH {graph} {{ ?member <urn:coa:anchor> ?f . {spec.segment_text} }} }}"
    node: CompValue = query_algebra(query)
    while node.name != "Graph":
        node = cast(CompValue, node_items(node)["p"])
    pattern = node_items(node).get("p")
    expr = node_items(pattern).get("expr") if isinstance(pattern, CompValue) and pattern.name == "Filter" else None
    bodies = exists_bodies(expr, anchored=bool(spec.anchor))
    helpers = peel_counts(node_items(cast(CompValue, pattern)).get("p") if expr is not None else pattern)[1]
    outer = {MEMBER, Variable("f")}
    return [(tag, *segment_atoms(body, outer, source)) for tag, body in bodies] + helper_atoms(helpers, outer, source)


def reference_member_segments(spec: MeasureSpec, source: Source) -> list[tuple[object, ...]]:
    """The requested shared-member segments' atoms, parsed from the spec's rendered segment text."""
    graph = URIRef(source.graph).n3()
    query = f"SELECT (COUNT(DISTINCT ?member) AS ?c) WHERE {{ GRAPH {graph} {{ {spec.segment_text} }} }}"
    node: CompValue = query_algebra(query)
    while node.name != "Project":
        node = cast(CompValue, node_items(node)["p"])
    _, group = aggregates_of(node)
    return member_atoms(group, source, anchored=bool(spec.anchor))


def unify_segments(
    left: tuple[object, ...],
    right: tuple[object, ...],
    mapping: dict[Variable, Variable],
    inverse: dict[Variable, Variable],
) -> bool:
    """Two EXISTS bodies match as multisets of their own atoms, extending the shared renaming."""
    found = equivalent(
        cast(list[tuple[object, ...]], list(left[1:])), cast(list[tuple[object, ...]], list(right[1:])), mapping
    )
    if found is None:
        return False
    mapping.update(found)
    inverse.update({value: key for key, value in found.items()})
    return True


def is_segment_tag(head: tuple[object, ...]) -> bool:
    """Whether an atom's head is a segment tag (split_units), so the atom is a segment body to unify as a whole."""
    return len(head) == 1 and isinstance(head[0], str) and SEGMENT_TAG.fullmatch(head[0]) is not None


def unify(left: object, right: object, mapping: dict[Variable, Variable], inverse: dict[Variable, Variable]) -> bool:
    """Structural equality up to a consistent bijective renaming of variables other than ?member."""
    if isinstance(left, tuple) and isinstance(right, tuple) and left[:1] == right[:1] and is_segment_tag(left[:1]):
        return unify_segments(left, right, mapping, inverse)
    if isinstance(left, Variable) and isinstance(right, Variable):
        if MEMBER in (left, right):
            return left == right
        if left in mapping or right in inverse:
            return mapping.get(left) == right and inverse.get(right) == left
        mapping[left], inverse[right] = right, left
        return True
    if isinstance(left, tuple) and isinstance(right, tuple):
        return len(left) == len(right) and all(unify(a, b, mapping, inverse) for a, b in zip(left, right, strict=True))
    return left == right


def equivalent(
    left: list[tuple[object, ...]], right: list[tuple[object, ...]], mapping: dict[Variable, Variable]
) -> dict[Variable, Variable] | None:
    """A renaming under which the two atom lists are equal as multisets, or None (small patterns: backtracking)."""
    if len(left) != len(right):
        return None
    if not left:
        return mapping
    first, rest = left[0], left[1:]
    for index, candidate in enumerate(right):
        trial, inverse = dict(mapping), {value: key for key, value in mapping.items()}
        if unify(first, candidate, trial, inverse):
            found = equivalent(rest, right[:index] + right[index + 1 :], trial)
            if found is not None:
                return found
    return None


IDENTITY_NAMES = {"anyFacts": "anyInvalid", "allMembers": "allInvalid"}


def pinned_identity() -> object:
    """The identity aggregate, normalized, as registered for the totals that carry it."""
    algebra = query_algebra("SELECT (SUM(IF(isIRI(?member), 0, 1)) AS ?x) WHERE { ?member ?p ?o }")
    node: CompValue = algebra
    while node.name != "AggregateJoin":
        node = cast(CompValue, node_items(node)["p"])
    return normalized(cast(list[CompValue], node_items(node)["A"])[0])


def total_side(
    node: object, source: Source, members: bool = False, admitted: list[tuple[object, ...]] | None = None
) -> tuple[str, Variable, list[tuple[object, ...]]]:
    """One ungrouped total: COUNT(DISTINCT ?x) AS ?name, plus the identity cell where registered, over a pattern."""
    if not isinstance(node, CompValue) or node.name != "ToMultiSet":
        raise profile_refusal("A total must be a compiler-generated subselect")
    project = child(node, "Project")
    names = [str(name) for name in cast(list[Variable], node_items(project).get("PV"))]
    bound, join = cell_bindings(project)
    group = child(join, "Group")
    if not names or node_items(group).get("expr") is not None:
        raise profile_refusal("A total projects ungrouped counts only")
    expected = [names[0], *([IDENTITY_NAMES[names[0]]] if names[0] in IDENTITY_NAMES else [])]
    if names != expected or (len(names) == 2 and bound[Variable(names[1])] != pinned_identity()):
        raise profile_refusal("A total projects exactly its registered cells")
    counts = [item for item in cast(list[CompValue], node_items(join)["A"]) if item.name == "Aggregate_Count"]
    count_node = counts[0] if len(counts) == 1 else None
    data = node_items(count_node) if count_node is not None else {}
    counted = data.get("vars")
    if count_node is None or data.get("distinct") != "DISTINCT" or not isinstance(counted, Variable):
        raise profile_refusal("A total must be a distinct count of a variable")
    if normalized(count_node) != bound[Variable(names[0])]:
        raise profile_refusal("A total's count is bound to the wrong cell")
    atoms = member_atoms(group, source) if members else pattern_atoms(group, source, None, admitted=admitted)
    return names[0], counted, atoms


def totals_sides(
    node: object, source: Source, admitted: list[tuple[object, ...]]
) -> dict[str, tuple[Variable, list[tuple[object, ...]]]]:
    """The totals branch: one or two total subselects joined only with each other."""
    if isinstance(node, CompValue) and node.name == "Join":
        sides = [total_side(node_items(node).get(key), source, admitted=admitted) for key in ("p1", "p2")]
    else:
        sides = [total_side(node, source, admitted=admitted)]
    result = {name: (counted, atoms) for name, counted, atoms in sides}
    if len(result) != len(sides):
        raise profile_refusal("Each total appears once")
    return result


TIME_VALUE = Variable("tg")


def dimension_atoms(spec: MeasureSpec) -> list[tuple[object, ...]]:
    """The registered dimension triples as pattern atoms: its hops, then the triple to ?d (or the time value ?tg)."""
    dimension = spec.dimension
    if dimension is None:
        return [("triple", MEMBER, URIRef(""), Variable("d"))]
    owner = "member" if dimension.subject == "member" else "f"
    value = str(TIME_VALUE) if dimension.buckets else "d"
    return [("triple", Variable(s), URIRef(p), Variable(o)) for s, p, o in dimension_triples(dimension, owner, value)]


def dimension_atom(spec: MeasureSpec) -> tuple[object, ...]:
    """The registered triple that binds the dimension's value."""
    return dimension_atoms(spec)[-1]


def is_dimension_atom(atom: tuple[object, ...], spec: MeasureSpec) -> bool:
    """Whether an atom belongs to the dimension: its triples, or the bucket table and bounds (they mention ?d, ?tg)."""
    return atom in dimension_atoms(spec) or mentions(atom, Variable("d")) or mentions(atom, TIME_VALUE)


def check_totals(spec: MeasureSpec, atoms: list[tuple[object, ...]], totals: object, source: Source) -> None:
    """The ?allFacts side uses the grouped pattern; ?anyFacts omits exactly the dimension triple (renamed)."""
    admitted = [unit for prefix in ("t_", "a_") for unit in registered_extras(spec, prefix=prefix)[0]]
    sides = totals_sides(totals, source, admitted)  # each side's filters then match the grouped side's, renamed
    if set(sides) != {"allFacts", "anyFacts"}:
        raise profile_refusal("The registered totals are ?allFacts and ?anyFacts")
    without = [atom for atom in atoms if not is_dimension_atom(atom, spec)]
    for name, expected in (("allFacts", atoms), ("anyFacts", without)):
        counted, side_atoms = sides[name]
        mapping = equivalent(expected, side_atoms, {})
        fact = (mapping or {}).get(Variable("f")) if spec.measure.fact_path else MEMBER
        if mapping is None or fact != counted:
            raise profile_refusal(f"?{name} must count the grouped facts over the registered pattern")


def mentions(value: object, variable: Variable) -> bool:
    """Whether a pattern atom mentions the variable anywhere."""
    if isinstance(value, (tuple, list)):
        return any(mentions(item, variable) for item in value)
    return value == variable


def order_by_dimension(node: CompValue) -> None:
    """Require ORDER BY ?d and nothing else."""
    conditions = cast(list[CompValue], node_items(node).get("expr") or [])
    if [(node_items(item).get("expr"), node_items(item).get("order")) for item in conditions] != [
        (Variable("d"), None)
    ]:
        raise profile_refusal("Grouped reads are ordered by the dimension only")


def guard_grouped(algebra: CompValue, spec: MeasureSpec, source: Source) -> None:
    """UNION form: Slice(n+2)/Project/OrderBy(?d)/Union(totals, grouped subselect)."""
    tables = {"values"} if spec.dimension is not None and spec.dimension.buckets else set()
    nullable = {"LeftJoin", "TrueFilter"} if nullable_dimension(spec) else set()
    nodes = compiled_nodes(algebra, anchored(spec, OUTER_NODES | tables | nullable))
    counts = {name: sum(node.name == name for node in nodes) for name in ("Slice", "Union", "OrderBy", "Graph")}
    if counts != {"Slice": 1, "Union": union_count(spec), "OrderBy": 1, "Graph": GROUPED_SIDES}:
        raise profile_refusal("The grouped read must be exactly the registered UNION form")
    root = node_items(algebra)
    expected = [Variable(name) for name in ["d", *cell_names(spec), "allFacts", "anyFacts", "anyInvalid"]]
    if root.get("datasetClause") is not None or root.get("PV") != expected:
        raise profile_refusal("Unsupported dataset or projection")
    limit = child(algebra, "Slice")
    if (node_items(limit).get("start"), node_items(limit).get("length")) != (0, grouped_limit(spec)):
        raise AdmissionError("guard", "resource_limit", "A grouped read must be LIMIT max_groups + 2 (+ 1 NULL group)")
    order = child(child(limit, "Project"), "OrderBy")
    order_by_dimension(order)
    union = child(order, "Union")
    side = node_items(union).get("p2")
    if not isinstance(side, CompValue) or side.name != "ToMultiSet":
        raise profile_refusal("The grouped side must be a compiler-generated subselect")
    project = child(side, "Project")
    join, group = aggregates_of(project)
    check_bindings(project, spec, grouped=True)
    if normalized(node_items(join)["A"]) != pinned_aggregates(spec, grouped=True):
        raise profile_refusal("Aggregates differ from the registered grouped cells")
    if node_items(group).get("expr") != [Variable("d")]:
        raise profile_refusal("The grouped side groups by the dimension only")
    dimension = {atom[1:] for atom in dimension_atoms(spec)}
    registered = registered_extras(spec, grouped=True)
    optional = dimension if nullable else None
    references = reference_segments(spec, source)
    atoms = pattern_atoms(
        group, source, expected_path(spec) | dimension, exists_count(spec), references, registered, optional=optional
    )
    check_anchor(spec, atoms, source)
    check_totals(spec, atoms, node_items(union).get("p1"), source)


def is_update(query: str) -> bool:
    """Whether the text is a SPARQL update (any update form is outside the read-only measure profile)."""
    try:
        parse_update(query)
    except (ParseBaseException, ValueError, TypeError, KeyError):
        return False
    return True


def parse(query: str) -> CompValue:
    """Parse and translate the composed query; an update form is a profile refusal, other text is invalid_query."""
    try:
        algebra: CompValue = query_algebra(query)
        return algebra
    except (ParseBaseException, ValueError, TypeError, KeyError) as error:
        if is_update(query):
            raise profile_refusal("Update forms are outside the measure profile") from error
        raise AdmissionError("guard", "invalid_query", "Generated SPARQL did not parse") from error


def scope(value: object, source: Source) -> None:
    """Graph and predicate scope over every operator, including translated EXISTS bodies, before any shape check."""
    if isinstance(value, CompValue):
        data = node_items(value)
        if value.name == "Graph" and data.get("term") != URIRef(source.graph):
            raise AdmissionError("guard", "graph_scope", "The query requests a different graph")
        if value.name == "BGP":
            trusted_triples(data.get("triples"), source)
        children = list(data.items())
        if value.name == "Builtin_EXISTS":
            children.append(("graph", getattr(value, "graph", None)))
        for key, item in children:
            if key != "_vars":
                scope(item, source)
    elif isinstance(value, (list, tuple)):
        for item in value:
            scope(item, source)


def guard_ungrouped(algebra: CompValue, spec: MeasureSpec, source: Source) -> None:
    """G-A: one SELECT, one Slice LIMIT 1, the pinned projection; no ordering, DISTINCT or subquery but the anchor."""
    nodes = compiled_nodes(
        algebra, anchored(spec, OUTER_NODES - {"Union", "Join", "ToMultiSet", "OrderBy", "OrderCondition"})
    )
    if sum(node.name == "Slice" for node in nodes) != 1 or sum(node.name == "Graph" for node in nodes) != 1:
        raise profile_refusal("Exactly one output limit and one trusted GRAPH are required")
    root = node_items(algebra)
    if root.get("datasetClause") is not None or root.get("PV") != projection_names(spec):
        raise profile_refusal("Unsupported dataset or projection")
    limit = child(algebra, "Slice")
    if (node_items(limit).get("start"), node_items(limit).get("length")) != (0, 1):
        raise AdmissionError("guard", "resource_limit", "An ungrouped measure read must be LIMIT 1")
    aggregate_chain(child(limit, "Project"), spec, source)


FLAT_NODES = (OUTER_NODES - {"Union", "Join", "ToMultiSet", "OrderBy", "OrderCondition"}) - {
    "Builtin_EXISTS",
    "Builtin_NOTEXISTS",
}


def check_flat_legal(spec: MeasureSpec) -> None:
    """A spec of the flat form is one the compiler may flatten (measure_compiler.is_flat), and carries no anchor."""
    if spec.flat and (not is_flat(spec) or spec.anchor or spec.anchor_text):
        raise profile_refusal("Only an AND-ed, included member read on the class takes the flat form")


def guard_flat(algebra: CompValue, spec: MeasureSpec, source: Source) -> None:
    """The flat member count: G-A's one SELECT, LIMIT 1 and pinned cells over one group with no EXISTS or subquery.

    The group's triples and filters pass the shared-member authoring rules (member_atoms) and must equal the spec's
    own flat pattern (its segments, then the class) up to renaming of the segments' helpers.
    """
    check_flat_legal(spec)
    nodes = compiled_nodes(algebra, FLAT_NODES)
    if sum(node.name == "Slice" for node in nodes) != 1 or sum(node.name == "Graph" for node in nodes) != 1:
        raise profile_refusal("Exactly one output limit and one trusted GRAPH are required")
    root = node_items(algebra)
    if root.get("datasetClause") is not None or root.get("PV") != projection_names(spec):
        raise profile_refusal("Unsupported dataset or projection")
    limit = child(algebra, "Slice")
    if (node_items(limit).get("start"), node_items(limit).get("length")) != (0, 1):
        raise AdmissionError("guard", "resource_limit", "An ungrouped measure read must be LIMIT 1")
    project = child(limit, "Project")
    join, group = aggregates_of(project)
    check_bindings(project, spec)
    if normalized(node_items(join)["A"]) != pinned_aggregates(spec):
        raise profile_refusal("Aggregates differ from the registered measure cells")
    if node_items(group).get("expr") is not None:
        raise profile_refusal("An ungrouped measure read must not group")
    if equivalent(reference_member_segments(spec, source), member_atoms(group, source), {}) is None:
        raise profile_refusal("The segments differ from the requested segments")


def check_simple_legal(spec: MeasureSpec) -> None:
    """A spec of the simple form is one the compiler may simplify (measure_compiler.is_simple), with no anchor."""
    if spec.simple and (not is_simple(spec) or spec.flat or spec.anchor or spec.anchor_text):
        raise profile_refusal("Only an AND-ed, included read on the class takes the simple form")


def graph_nodes(value: object) -> list[CompValue]:
    """Every GRAPH node of an algebra, subqueries included."""
    found: list[CompValue] = []
    if isinstance(value, CompValue):
        if value.name == "Graph":
            found.append(value)
        for key, item in node_items(value).items():
            if key != "_vars":
                found.extend(graph_nodes(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(graph_nodes(item))
    return found


def guard_simple(query: str, algebra: CompValue, spec: MeasureSpec, source: Source, registered: str) -> None:
    """The simple read is exactly the text its spec registers, and its one GRAPH holds a legal segment pattern.

    ``registered`` is the spec's own rendering (count or measure read: render_simple; members read:
    render_simple_members). The parsed algebra and the raw parse must both equal it, so any added, dropped or changed
    triple, filter, aggregate, DISTINCT, ordering or limit refuses; the segments then pass the shared-member authoring
    rules (member_atoms). The identity of members is not checked in this form (measure_compiler module docstring).
    """
    check_simple_legal(spec)
    if normalized(algebra) != normalized(parse(registered)) or raw_form(parse_query(query)) != raw_form(
        parse_query(registered)
    ):
        raise profile_refusal("The read differs from its registered simple shape")
    graphs = graph_nodes(algebra)
    if len(graphs) != 1:
        raise profile_refusal("Exactly one trusted GRAPH is required")
    graph_member_atoms(graphs[0], source)


def guard_simple_measure(query: str, algebra: CompValue, spec: MeasureSpec, source: Source) -> None:
    """A count or measure read of the simple form."""
    guard_simple(query, algebra, spec, source, render_simple(spec, (), source))


def member_atoms(group: CompValue, source: Source, anchored: bool = False) -> list[tuple[object, ...]]:
    """A shared-member segment pattern: fixed-term triples, legacy parameter VALUES and typed filters only.

    With OR or NOT the segments are correlated EXISTS / NOT EXISTS bodies instead: see exists_atoms.
    """
    return graph_member_atoms(child(group, "Graph"), source, anchored)


def graph_member_atoms(graph: CompValue, source: Source, anchored: bool = False) -> list[tuple[object, ...]]:
    """``member_atoms`` of one GRAPH node; ``anchored`` when its anchor was rendered apart (segment_text)."""
    if node_items(graph).get("term") != URIRef(source.graph):
        raise AdmissionError("guard", "graph_scope", "The query requests a different graph")
    pattern = node_items(graph).get("p")
    filters: list[object] = []
    inner = pattern
    while isinstance(inner, CompValue) and inner.name == "Filter":
        filters.append(node_items(inner).get("expr"))
        inner = node_items(inner).get("p")
    inner, helpers = peel_counts(inner)
    anchor, inner = peel_anchor(inner)
    if anchor is not None or helpers or any(has_nested_exists(expr) for expr in filters):
        return exists_atoms(inner, filters, source, anchor, anchored, helpers)
    nodes = walk_exists(pattern)
    pattern = inner
    triples, parameters = pattern_parts(pattern)
    trusted_triples(triples, source)
    member_bound_by_triples(triples, parameters)
    profile_roles(triples, parameters)
    own_filters(filters, {term for triple in triples for term in triple if isinstance(term, Variable)} | parameters)
    numbers = number_parameters(nodes)
    for expr in filters:
        for unit in filter_units(expr):
            typed_comparison(unit, numbers)
    values = [value_pairs(node) for node in nodes if node.name == "values"]
    return (
        [("triple", *triple) for triple in triples]
        + [("values", value) for value in values]
        + [("filter", normalized(expr)) for expr in filters]
    )


def exists_atoms(
    pattern: object,
    filters: list[object],
    source: Source,
    anchor: CompValue | None = None,
    anchored: bool = False,
    helpers: list[CompValue] | None = None,
) -> list[tuple[object, ...]]:
    """A member pattern whose segments are EXISTS / NOT EXISTS bodies: outer triples only, then each checked body.

    Bodies share only ?member; the caller compares the whole against the spec's rendering, so nothing can be added.
    """
    triples, parameters = pattern_parts(pattern)
    if parameters:
        raise profile_refusal("Parameter VALUES belong inside their segment")
    trusted_triples(triples, source)
    bodies, others = split_units([unit for expr in filters for unit in conjuncts(expr)], anchored or anchor is not None)
    if others:
        raise profile_refusal("Only EXISTS segments may filter a member count")
    outer = {term for triple in triples for term in triple if isinstance(term, Variable)}
    return (
        [("triple", *triple) for triple in triples]
        + ([anchor_atoms(anchor, outer, source)] if anchor is not None else [])
        + [(tag, *segment_atoms(body, outer, source)) for tag, body in bodies]
        + helper_atoms(helpers or [], outer, source)
    )


def check_member_totals(spec: MeasureSpec, atoms: list[tuple[object, ...]], totals: object, source: Source) -> None:
    """?allMembers counts members over the segments only; ?dimMembers over the grouped pattern."""
    data = node_items(totals) if isinstance(totals, CompValue) else {}
    nodes = [data.get("p1"), data.get("p2")] if isinstance(totals, CompValue) and totals.name == "Join" else [totals]
    sides = {
        name: (counted, side) for name, counted, side in (total_side(node, source, members=True) for node in nodes)
    }
    expected = {"allMembers": [atom for atom in atoms if atom != dimension_atom(spec)], "dimMembers": atoms}
    if set(sides) != set(expected):
        raise profile_refusal("The member totals differ from the registered totals")
    for name, pattern in expected.items():
        counted, side = sides[name]
        if counted != MEMBER or equivalent(pattern, side, {}) is None:
            raise profile_refusal(f"?{name} must count members over its registered pattern")


def guard_member_coverage(algebra: CompValue, spec: MeasureSpec, source: Source) -> None:
    """The member-coverage UNION form: ?allMembers over the segment pattern, UNION the count grouped by dimension."""
    # EXISTS only where the spec renders it (OR or NOT): the atoms below must equal the spec's own segments.
    either = spec.segment_logic == "OR" and spec.segment_group > 1
    allowed = OUTER_NODES if either or spec.excluded or spec.segment_groups else OUTER_NODES - {"Builtin_EXISTS"}
    nodes = compiled_nodes(algebra, anchored(spec, allowed) | {"values", "Builtin_isNUMERIC"})
    counts = {name: sum(node.name == name for node in nodes) for name in ("Slice", "Union", "OrderBy", "Graph")}
    if counts != {"Slice": 1, "Union": union_count(spec), "OrderBy": 1, "Graph": GROUPED_SIDES}:
        raise profile_refusal("The grouped member count must be exactly the registered UNION form")
    root = node_items(algebra)
    names = ("d", "count", "invalid", "allMembers", "allInvalid", "dimMembers")
    if root.get("datasetClause") is not None or root.get("PV") != [Variable(n) for n in names]:
        raise profile_refusal("Unsupported dataset or projection")
    limit = child(algebra, "Slice")
    if (node_items(limit).get("start"), node_items(limit).get("length")) != (0, spec.max_groups + 2):
        raise AdmissionError("guard", "resource_limit", "A grouped read must be LIMIT max_groups + 2")
    order = child(child(limit, "Project"), "OrderBy")
    order_by_dimension(order)
    union = child(order, "Union")
    grouped_project = child(cast(CompValue, node_items(union).get("p2")), "Project")
    join, group = aggregates_of(grouped_project)
    check_bindings(grouped_project, spec, grouped=True)
    if normalized(node_items(join)["A"]) != pinned_aggregates(spec, grouped=True) or node_items(group).get("expr") != [
        Variable("d")
    ]:
        raise profile_refusal("The grouped side differs from the registered member count")
    atoms = member_atoms(group, source)
    check_anchor(spec, atoms, source)
    if atoms.count(dimension_atom(spec)) != 1:
        raise profile_refusal("The grouped side must add exactly the dimension triple")
    segment_part = [atom for atom in atoms if atom != dimension_atom(spec) and atom[:1] != (ANCHOR,)]
    if equivalent(reference_member_segments(spec, source), segment_part, {}) is None:
        raise profile_refusal("The segments differ from the requested segments")
    if sum(mentions(atom, Variable("d")) for atom in atoms) != 1:
        raise profile_refusal("A segment must not use the group variable")
    check_member_totals(spec, atoms, node_items(union).get("p1"), source)


def guard_as_of(algebra: CompValue, spec: MeasureSpec, source: Source) -> None:
    """As-of form: Slice(1)/Project/OrderBy(DESC ?asOf)/AggregateJoin/Group(?asOf) over the registered path."""
    nodes = compiled_nodes(algebra, anchored(spec, OUTER_NODES - {"Union", "Join", "ToMultiSet"}))
    if sum(node.name == "Slice" for node in nodes) != 1 or sum(node.name == "Graph" for node in nodes) != 1:
        raise profile_refusal("Exactly one output limit and one trusted GRAPH are required")
    root = node_items(algebra)
    if root.get("datasetClause") is not None or root.get("PV") != [AS_OF, *projection_names(spec)]:
        raise profile_refusal("Unsupported dataset or projection")
    limit = child(algebra, "Slice")
    if (node_items(limit).get("start"), node_items(limit).get("length")) != (0, 1):
        raise AdmissionError("guard", "resource_limit", "An as-of read must be LIMIT 1")
    order = child(child(limit, "Project"), "OrderBy")
    conditions = cast(list[CompValue], node_items(order).get("expr") or [])
    expected_order = [(Variable("badTimes"), "DESC"), (AS_OF, "DESC")]
    if [(node_items(item).get("expr"), node_items(item).get("order")) for item in conditions] != expected_order:
        raise profile_refusal("An as-of read is ordered by snapshot-date validity, then the date, newest first")
    join, group = aggregates_of(order)
    check_bindings(order, spec, grouped=True, group="asOf")
    if normalized(node_items(join)["A"]) != pinned_aggregates(spec, grouped=True, group="asOf"):
        raise profile_refusal("Aggregates differ from the registered as-of cells")
    if node_items(group).get("expr") != [AS_OF]:
        raise profile_refusal("An as-of read groups by the snapshot date only")
    atoms = pattern_atoms(
        group,
        source,
        expected_path(spec),
        exists_count(spec),
        reference_segments(spec, source),
        registered_extras(spec),
    )
    check_anchor(spec, atoms, source)


NEGATION = re.compile(r"Variable\('((?:t_|a_)?)q\d+n'\)")  # notEquals' own NOT EXISTS, not a segment's


def raw_form(value: object) -> object:
    """A comparable form of the raw parse, which keeps what translation drops (the FILTER inside an EXISTS)."""
    if isinstance(value, CompValue):
        return (value.name, tuple(sorted((key, raw_form(item)) for key, item in value.items())))
    if isinstance(value, ParseResults):
        named = tuple(sorted((key, raw_form(item)) for key, item in value.items()))  # type: ignore[no-untyped-call]
        return ("ParseResults", tuple(raw_form(item) for item in value), named)
    if isinstance(value, (list, tuple)):
        return tuple(raw_form(item) for item in value)
    return value


def raw_negations(value: object) -> list[tuple[str, str]]:
    """Every notEquals NOT EXISTS in a raw parse, as (side prefix, its raw form)."""
    found: list[tuple[str, str]] = []
    if isinstance(value, CompValue) and value.name == "Builtin_NOTEXISTS":
        form = repr(raw_form(value))
        side = NEGATION.search(form)
        if side is not None:
            found.append((side.group(1), form))
    items = (
        value.values()
        if isinstance(value, CompValue)
        else value
        if isinstance(value, (list, tuple, ParseResults))
        else ()
    )
    for item in items:
        found.extend(raw_negations(item))
    return found


def check_negations(raw: object, spec: MeasureSpec) -> None:
    """The notEquals NOT EXISTS, FILTER included, must be exactly the compiler's rendering for each side."""
    found = raw_negations(raw)
    for side in {""} | {prefix for prefix, _ in found}:
        lines = " ".join(path_lines(spec, side))
        registered = sorted(form for _, form in raw_negations(parse_query(f"SELECT * WHERE {{ {lines} }}")))
        if sorted(form for prefix, form in found if prefix == side) != registered:
            raise profile_refusal("A notEquals value check differs from the registered one")


def guard_measure_query(query: str, spec: MeasureSpec, source: Source) -> None:
    """Recheck the fully composed measure query against its registered shape."""
    algebra = parse(query)
    if node_items(algebra).get("datasetClause") is not None:
        raise profile_refusal("FROM and FROM NAMED are outside the measure profile")
    scope(algebra, source)
    check_helper_names(algebra)
    try:
        raw = parse_query(query)  # parsed again: translation mutates EXISTS bodies
        pristine_segments(raw)
        check_negations(raw, spec)
        if spec.as_of_predicate is not None:
            guard_as_of(algebra, spec, source)
            return
        if spec.simple:
            guard_simple_measure(query, algebra, spec, source)
            return
        if spec.flat:
            guard_flat(algebra, spec, source)
            return
        if spec.dimension is None:  # filtered member counts take the one-statement measure shape too
            guard_ungrouped(algebra, spec, source)
        elif spec.measure.aggregate == "MEMBER_COUNT":
            guard_member_coverage(algebra, spec, source)
        else:
            guard_grouped(algebra, spec, source)
    except AdmissionError as error:
        if error.payload.code == "unsupported_query":  # an authoring rule inside the measure profile
            raise profile_refusal(error.payload.message) from error
        raise
