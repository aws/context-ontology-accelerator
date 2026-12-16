# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The registered OR cohort shape, built from the catalog and request only.

The expected algebra comes from the frozen members/count compiler, never from the cohort renderer: the outer chain
of the one-condition read (projection, COUNT(DISTINCT ?member) or DISTINCT, ORDER BY, LIMIT, one trusted GRAPH), and
inside the GRAPH one UNION branch per condition, each the condition's own one-condition pattern. Both are compared
with the submitted text's algebra up to a consistent renaming of every variable except ?member.
"""

from __future__ import annotations

from typing import Literal, cast

from pyparsing import ParseBaseException
from rdflib import URIRef, Variable
from rdflib.plugins.sparql.algebra import translateGroupGraphPattern
from rdflib.plugins.sparql.parserutils import CompValue

from coa_metric_graph.compiler import occurrence_lines, render_query
from coa_metric_graph.models import AdmissionError, Condition, Source
from coa_metric_graph.sparql_parsing import query_algebra

MEMBER = Variable("member")
Names = tuple[dict[Variable, Variable], dict[Variable, Variable]]


def refused(message: str) -> AdmissionError:
    """A query outside the registered OR cohort shape."""
    return AdmissionError("guard", "unsupported_query", message)


def algebra(query: str) -> CompValue:
    """The translated algebra of a query text."""
    try:
        node: CompValue = query_algebra(query)
        return node
    except (ParseBaseException, ValueError, TypeError, KeyError) as error:
        raise AdmissionError("guard", "invalid_query", "The member-set query did not parse") from error


def bound(left: Variable, right: Variable, names: Names) -> bool:
    """A consistent bijective renaming; ?member is never renamed."""
    if MEMBER in (left, right):
        return left == right
    forward, inverse = names
    if left in forward or right in inverse:
        return forward.get(left) == right and inverse.get(right) == left
    forward[left], inverse[right] = right, left
    return True


def same_node(left: CompValue, right: object, names: Names, stop: tuple[object, object]) -> bool:
    """Two operators with the same name and operands; at the GRAPH pair only the graph term is compared."""
    if not isinstance(right, CompValue) or left.name != right.name:
        return False
    if (left, right) == stop or (left is stop[0] and right is stop[1]):
        return dict.get(left, "term") == dict.get(right, "term")
    keys = set(left) - {"_vars"}
    return keys == set(right) - {"_vars"} and all(
        same(dict.__getitem__(left, key), dict.__getitem__(right, key), names, stop) for key in sorted(keys)
    )


def same_rows(left: dict[object, object], right: object, names: Names, stop: tuple[object, object]) -> bool:
    """Two VALUES rows: the same terms bound to correspondingly renamed variables."""
    if not isinstance(right, dict) or len(left) != len(right):
        return False
    pairs = zip(
        sorted(left.items(), key=lambda item: str(item[1])),
        sorted(right.items(), key=lambda item: str(item[1])),
        strict=False,
    )
    return all(same(a_key, b_key, names, stop) and same(a, b, names, stop) for (a_key, a), (b_key, b) in pairs)


def same(left: object, right: object, names: Names, stop: tuple[object, object] = (None, None)) -> bool:
    """Structural equality up to the renaming; the stop pair (the two GRAPH operators) compares terms only."""
    if isinstance(left, Variable):
        return isinstance(right, Variable) and bound(left, right, names)
    if isinstance(left, CompValue):
        return same_node(left, right, names, stop)
    if isinstance(left, dict):
        return same_rows(left, right, names, stop)
    if isinstance(left, list | tuple):
        return (
            isinstance(right, list | tuple)
            and len(left) == len(right)
            and all(same(a, b, names, stop) for a, b in zip(left, right, strict=True))
        )
    return type(left) is type(right) and left == right


def graph_of(node: CompValue) -> CompValue:
    """The read's one GRAPH operator, following the outer chain."""
    while node.name != "Graph":
        child = dict.get(node, "p")
        if not isinstance(child, CompValue):
            raise refused("The member-set query has no trusted GRAPH")
        node = child
    return node


def branches(node: object) -> list[object]:
    """The flattened UNION branches inside the GRAPH."""
    if isinstance(node, CompValue) and node.name == "Union":
        return branches(dict.get(node, "p1")) + branches(dict.get(node, "p2"))
    return [node]


def guard_union(
    query: str, conditions: tuple[Condition, ...], source: Source, read: Literal["members", "count"]
) -> None:
    """Refuse an OR cohort text that is not the registered shape for these conditions."""
    submitted = algebra(query)
    expected = algebra(render_query(conditions[:1], source, read))
    inner, outer = graph_of(submitted), graph_of(expected)
    if dict.get(outer, "term") != URIRef(source.graph) or not same(submitted, expected, ({}, {}), (inner, outer)):
        raise refused("The OR member-set read is not the registered projection, limit and graph")
    parts = branches(dict.get(inner, "p"))
    if len(parts) != len(conditions):
        raise refused("The OR member-set read must have one UNION branch per condition")
    for part, condition in zip(parts, conditions, strict=True):
        own = dict.get(graph_of(algebra(render_query((condition,), source, read))), "p")
        if not same(part, cast(object, own), ({}, {})):
            raise refused("A UNION branch is not its condition's registered pattern")


def variables_of(node: object) -> set[Variable]:
    """Every variable in an algebra subtree, VALUES rows included."""
    if isinstance(node, Variable):
        return {node}
    if isinstance(node, dict):
        items = [item for key, value in node.items() if key != "_vars" for item in (key, value)]
        return set().union(*(variables_of(item) for item in items))
    if isinstance(node, list | tuple):
        return set().union(*(variables_of(item) for item in node))
    return set()


def negated_bodies(expr: object) -> list[CompValue]:
    """The NOT EXISTS operands of the filter over the included pattern (a conjunction of them, nothing else)."""
    if isinstance(expr, CompValue) and expr.name == "ConditionalAndExpression":
        parts = [dict.get(expr, "expr"), *cast(list[object], dict.get(expr, "other"))]
        return [body for part in parts for body in negated_bodies(part)]
    if isinstance(expr, CompValue) and expr.name == "Builtin_NOTEXISTS":
        return [expr]
    raise refused("Only NOT EXISTS segments may filter the included pattern")


def own_pattern(condition: Condition, source: Source) -> object:
    """A condition's own pattern from the members/count compiler's occurrence lines, translated as a NOT EXISTS body."""
    values, body = occurrence_lines(condition, 0)
    probe = (
        f"SELECT ?member WHERE {{ GRAPH {URIRef(source.graph).n3()} {{ ?member <urn:coa:anchor> ?anchor . "
        f"FILTER NOT EXISTS {{ {' '.join(values + body)} }} }} }}"
    )
    found = dict.get(graph_of(algebra(probe)), "p")
    return negated_pattern(negated_bodies(dict.get(cast(CompValue, found), "expr"))[0])


def negated_pattern(node: CompValue) -> object:
    """The translated pattern of one NOT EXISTS (translateExists assigns it as an attribute)."""
    body = getattr(node, "graph", None)
    if isinstance(body, CompValue) and body.name == "GroupGraphPatternSub":
        return translateGroupGraphPattern(body)
    return body


def guard_exclusion(
    query: str,
    conditions: tuple[Condition, ...],
    excluded: tuple[int, ...],
    source: Source,
    read: Literal["members", "count"],
) -> None:
    """Refuse an excluding cohort text that is not { included } FILTER NOT EXISTS { excluded } for these conditions."""
    included = tuple(condition for index, condition in enumerate(conditions) if index not in excluded)
    submitted, expected = algebra(query), algebra(render_query(included, source, read))
    inner, outer = graph_of(submitted), graph_of(expected)
    if dict.get(outer, "term") != URIRef(source.graph) or not same(submitted, expected, ({}, {}), (inner, outer)):
        raise refused("The excluding member-set read is not the registered projection, limit and graph")
    pattern = dict.get(inner, "p")
    if not isinstance(pattern, CompValue) or pattern.name != "Filter":
        raise refused("The excluding member-set read must filter its included pattern with NOT EXISTS")
    if not same(dict.get(pattern, "p"), dict.get(outer, "p"), ({}, {})):
        raise refused("The included pattern is not the registered one")
    bodies = negated_bodies(dict.get(pattern, "expr"))
    shared = variables_of(dict.get(pattern, "p")) - {MEMBER}
    if any(variables_of(negated_pattern(body)) & shared for body in bodies):  # only ?member is shared
        raise refused("A NOT EXISTS segment may share only ?member with the included pattern")
    if len(bodies) != len(excluded):
        raise refused("The excluding member-set read must have one NOT EXISTS per excluded segment")
    for body, index in zip(bodies, excluded, strict=True):
        if not same(negated_pattern(body), own_pattern(conditions[index], source), ({}, {})):
            raise refused("A NOT EXISTS is not its excluded segment's registered pattern")
