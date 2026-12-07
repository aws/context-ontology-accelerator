# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Inspect composed SPARQL algebra independently of body text admission."""

from __future__ import annotations

from typing import Literal, cast

from pyparsing import ParseBaseException
from rdflib import Literal as RdfLiteral
from rdflib import URIRef, Variable
from rdflib.namespace import XSD
from rdflib.plugins.sparql.parserutils import CompValue

from coa_metric_graph.models import AdmissionError, Source
from coa_metric_graph.sparql_parsing import query_algebra

_NODES = {
    "SelectQuery",
    "Slice",
    "Distinct",
    "Project",
    "OrderBy",
    "OrderCondition",
    "Join",
    "ToMultiSet",
    "values",
    "Graph",
    "Filter",
    "BGP",
    "RelationalExpression",
    "ConditionalAndExpression",
    "Builtin_isNUMERIC",
    "Extend",
    "AggregateJoin",
    "Aggregate_Count",
    "Aggregate_Sum",
    "Group",
}
_AGGREGATES = {"Aggregate_Count", "Aggregate_Sum"}
_COUNT_PV = (Variable("count"), Variable("invalid"))
_MEMBER = Variable("member")
NUMERIC_DATATYPES = {
    XSD[name]
    for name in (
        "decimal",
        "integer",
        "double",
        "float",
        "long",
        "int",
        "short",
        "byte",
        "nonNegativeInteger",
        "nonPositiveInteger",
        "negativeInteger",
        "positiveInteger",
        "unsignedLong",
        "unsignedInt",
        "unsignedShort",
        "unsignedByte",
    )
}
_SPINES = {
    "members": ("Slice", "Distinct", "Project", "OrderBy", "Graph"),
    "count": ("Slice", "Project", "Extend", "Extend", "AggregateJoin", "Group", "Graph"),
}


def node_items(node: CompValue) -> dict[str, object]:
    """Read dynamic RDFLib nodes through an explicit object boundary."""
    return cast(dict[str, object], dict(node))


def inspect_triples(value: object, source: Source, in_graph: bool) -> None:
    """Require every algebra triple to be in the trusted named graph."""
    if not in_graph or not isinstance(value, list):
        raise AdmissionError("guard", "graph_scope", "An emitted triple is outside its trusted graph")
    for triple in value:
        if not isinstance(triple, tuple) or len(triple) != 3:
            raise AdmissionError("guard", "unsupported_query", "Malformed emitted triple")
        predicate: object = triple[1]
        if not isinstance(predicate, URIRef) or str(predicate) not in source.predicates:
            raise AdmissionError("guard", "predicate_scope", "An emitted predicate is not trusted")


def inspect_node(node: CompValue, source: Source, in_graph: bool) -> bool:
    """Apply a finite algebra allowlist and trusted graph/predicate scope."""
    if node.name not in _NODES:
        raise AdmissionError("guard", "unsupported_query", "Unsupported composed query operation")
    data = node_items(node)
    if node.name == "Graph":
        if in_graph or data.get("term") != URIRef(source.graph):
            raise AdmissionError("guard", "graph_scope", "The query requests a different graph")
        return True
    if node.name == "BGP":
        inspect_triples(data.get("triples"), source, in_graph)
    if node.name == "RelationalExpression" and data.get("op") not in {"=", "!=", "<", "<=", ">", ">="}:
        raise AdmissionError("guard", "unsupported_query", "Unsupported composed comparison")
    if node.name == "Aggregate_Count" and (
        data.get("distinct") != "DISTINCT" or data.get("vars") != Variable("member")
    ):
        raise AdmissionError("guard", "unsupported_query", "Only distinct member counts are supported")
    return in_graph


def is_member_iri_test(value: object) -> bool:
    """Recognize exactly isIRI(?member)."""
    return isinstance(value, CompValue) and value.name == "Builtin_isIRI" and node_items(value).get("arg") == _MEMBER


def member_order(node: CompValue) -> None:
    """Require ORDER BY ASC(isIRI(?member)) ?member, so any non-IRI member falls inside the output limit."""
    conditions = node_items(node).get("expr")
    keys = [
        (node_items(item).get("order"), node_items(item).get("expr"))
        for item in (conditions if isinstance(conditions, list) else [])
        if isinstance(item, CompValue) and item.name == "OrderCondition"
    ]
    if len(keys) != 2 or keys[0][0] != "ASC" or not is_member_iri_test(keys[0][1]) or keys[1] != (None, _MEMBER):
        raise AdmissionError("guard", "unsupported_query", "Members must be ordered with non-IRI identities first")


def identity_aggregate(node: CompValue) -> None:
    """Admit only SUM(IF(isIRI(?member), 0, 1)), which counts qualifying non-IRI members."""
    data = node_items(node)
    condition = data.get("vars")
    branches = node_items(condition) if isinstance(condition, CompValue) and condition.name == "Builtin_IF" else {}
    if (
        data.get("distinct") == "DISTINCT"
        or not is_member_iri_test(branches.get("arg1"))
        or (branches.get("arg2"), branches.get("arg3")) != (RdfLiteral(0), RdfLiteral(1))
    ):
        raise AdmissionError("guard", "unsupported_query", "Only the member identity aggregate is supported")


def count_bindings(nodes: list[CompValue]) -> None:
    """Bind ?count to the one distinct member count and ?invalid to the one identity aggregate, ungrouped, unordered."""
    aggregates = [node for node in nodes if node.name in _AGGREGATES]
    extends = {node_items(node).get("var"): node_items(node).get("expr") for node in nodes if node.name == "Extend"}
    grouped = any(node_items(node).get("expr") is not None for node in nodes if node.name == "Group")
    ordered = any(node.name == "OrderBy" for node in nodes)
    names = [node.name for node in aggregates]
    results = [node_items(node).get("res") for node in aggregates]
    if (
        grouped
        or ordered
        or names != ["Aggregate_Count", "Aggregate_Sum"]
        or extends != dict(zip(_COUNT_PV, results, strict=True))
    ):
        raise AdmissionError("guard", "unsupported_query", "Count reads require the member count and identity check")


def walk(value: object, source: Source, *, in_graph: bool = False) -> list[CompValue]:
    """Walk parsed algebra while preserving named-graph context."""
    nodes: list[CompValue] = []
    if isinstance(value, CompValue):
        nodes.append(value)
        scoped = inspect_node(value, source, in_graph)
        children = node_items(value)
        if value.name == "Aggregate_Sum":
            identity_aggregate(value)
            children = {}
        elif value.name == "OrderBy":
            member_order(value)
            children = {"p": children.get("p")}
        for key, item in children.items():
            if key != "_vars":
                nodes.extend(walk(item, source, in_graph=scoped))
    elif isinstance(value, (list, tuple)):
        for item in value:
            nodes.extend(walk(item, source, in_graph=in_graph))
    return nodes


def is_numeric_literal(term: object) -> bool:
    """Any literal of an XSD numeric datatype, not only xsd:decimal."""
    return isinstance(term, RdfLiteral) and term.datatype in NUMERIC_DATATYPES


def number_parameters(nodes: list[CompValue]) -> set[Variable]:
    """Variables that parameter VALUES bind to numeric literals."""
    return {
        variable
        for node in nodes
        if node.name == "values"
        for row in cast(list[dict[Variable, object]], node_items(node).get("res") or [])
        for variable, value in row.items()
        if is_numeric_literal(value)
    }


def filter_units(expr: object) -> list[object]:
    """Split a filter conjunction into units, keeping each isNumeric(?v) && comparison together."""
    if not isinstance(expr, CompValue) or expr.name != "ConditionalAndExpression":
        return [expr]
    data = node_items(expr)
    others = cast(list[object], data.get("other") or [])
    if (
        isinstance(data.get("expr"), CompValue)
        and cast(CompValue, data["expr"]).name == "Builtin_isNUMERIC"
        and len(others) == 1
    ):
        return [expr]
    return filter_units(data.get("expr")) + [unit for other in others for unit in filter_units(other)]


def comparison_operands(comparison: object) -> tuple[object, object]:
    """Both operands of a comparison, refused unless each is a plain variable, literal or IRI (never an expression)."""
    data = (
        node_items(comparison)
        if isinstance(comparison, CompValue) and comparison.name == "RelationalExpression"
        else {}
    )
    pair = (data.get("expr"), data.get("other"))
    if not all(isinstance(term, (Variable, RdfLiteral, URIRef)) for term in pair):
        raise AdmissionError("guard", "unsupported_query", "Comparison operands must be variables or RDF terms")
    return pair


def typed_comparison(unit: object, numbers: set[Variable]) -> None:
    """Admit isNumeric(?v) && ?v OP number, or a comparison that involves no number."""

    def is_number(term: object) -> bool:
        return term in numbers or is_numeric_literal(term)

    if isinstance(unit, CompValue) and unit.name == "ConditionalAndExpression":
        data = node_items(unit)
        guard, comparison = node_items(cast(CompValue, data["expr"])).get("arg"), cast(list[object], data["other"])[0]
        pair = comparison_operands(comparison)
        if (
            isinstance(guard, Variable)
            and guard not in numbers
            and guard in pair
            and is_number(pair[1 - pair.index(guard)])
        ):
            return
    elif isinstance(unit, CompValue) and unit.name == "RelationalExpression":
        pair = comparison_operands(unit)
        if not any(isinstance(a, Variable) and a not in numbers and is_number(b) for a, b in (pair, pair[::-1])):
            return
    raise AdmissionError(
        "guard", "unsupported_query", "Numeric comparisons must be guarded by isNumeric on the data value"
    )


def graph_pattern(algebra: CompValue, read: str) -> object:
    """Follow the compiled operator chain from the SELECT to the trusted GRAPH; return the pattern under its filters."""
    node = algebra
    for name in _SPINES[read]:
        child = node_items(node).get("p")
        if not isinstance(child, CompValue) or child.name != name:
            raise AdmissionError(
                "guard", "unsupported_query", "The query does not have the compiled operator structure"
            )
        node = child
    pattern = node_items(node).get("p")
    while isinstance(pattern, CompValue) and pattern.name == "Filter":
        pattern = node_items(pattern).get("p")
    return pattern


def pattern_parts(node: object) -> tuple[list[tuple[object, ...]], set[Variable]]:
    """Admit only joins of graph triples and parameter VALUES; return the triples and the VALUES variables."""
    data = node_items(node) if isinstance(node, CompValue) else {}
    name = node.name if isinstance(node, CompValue) else None
    if name == "Join":
        left, right = pattern_parts(data.get("p1")), pattern_parts(data.get("p2"))
        return left[0] + right[0], left[1] | right[1]
    if name == "BGP":
        return [tuple(triple) for triple in cast(list[tuple[object, ...]], data.get("triples"))], set()
    inner = data.get("p")
    if name == "ToMultiSet" and isinstance(inner, CompValue) and inner.name == "values":
        rows = cast(list[dict[Variable, object]], node_items(inner).get("res") or [])
        variables = {variable for row in rows for variable in row}
        if _MEMBER not in variables and len(rows) == 1:
            return [], variables
    raise AdmissionError("guard", "unsupported_query", "Only graph triples and parameter VALUES may form the pattern")


def profile_roles(triples: list[tuple[object, ...]], parameters: set[Variable]) -> None:
    """The authoring profile: ?member is a triple subject and never an object; a parameter is never a subject."""
    if not any(triple[0] == _MEMBER for triple in triples) or any(triple[2] == _MEMBER for triple in triples):
        raise AdmissionError("guard", "unsupported_query", "The member must be a triple subject, never an object")
    if any(triple[0] in parameters for triple in triples):
        raise AdmissionError("guard", "unsupported_query", "A parameter must not be a triple subject")


def member_bound_by_triples(triples: list[tuple[object, ...]], parameters: set[Variable]) -> None:
    """Require ?member in a graph triple and every triple connected to it through nonparameter variables."""
    connected, remaining = {_MEMBER}, list(triples)
    if not any(_MEMBER in (triple[0], triple[2]) for triple in triples):
        raise AdmissionError("guard", "unsupported_query", "The member must be bound by a trusted graph triple")
    while remaining:
        ready = [triple for triple in remaining if triple[0] in connected or triple[2] in connected]
        if not ready:
            raise AdmissionError("guard", "unsupported_query", "Every triple must connect to the member")
        for triple in ready:
            connected.update(
                term for term in (triple[0], triple[2]) if isinstance(term, Variable) and term not in parameters
            )
            remaining.remove(triple)


def typed_filters(nodes: list[CompValue]) -> None:
    """Check every filter unit against the numeric parameters bound by VALUES."""
    numbers = number_parameters(nodes)
    for node in nodes:
        if node.name == "Filter":
            for unit in filter_units(node_items(node).get("expr")):
                typed_comparison(unit, numbers)


def guard_query(query: str, source: Source, read: Literal["members", "count"]) -> None:
    """Recheck the fully composed query's structure, limits and authority."""
    try:
        algebra = query_algebra(query)
    except (ParseBaseException, ValueError, TypeError, KeyError) as error:
        raise AdmissionError("guard", "invalid_query", "Generated SPARQL did not parse") from error
    nodes = walk(algebra, source)
    names = [node.name for node in nodes]
    root = node_items(algebra)
    projection = [Variable("member")] if read == "members" else list(_COUNT_PV)
    if root.get("datasetClause") is not None or root.get("PV") != projection:
        raise AdmissionError("guard", "unsupported_query", "Unsupported dataset or projection")
    slices = [node_items(node) for node in nodes if node.name == "Slice"]
    expected_limit = source.max_rows + 1 if read == "members" else 1
    if len(slices) != 1 or slices[0].get("length") != expected_limit or slices[0].get("start") != 0:
        raise AdmissionError("guard", "resource_limit", "Generated query does not enforce its output limit")
    if names.count("Graph") != 1 or names.count("SelectQuery") != 1:
        raise AdmissionError("guard", "unsupported_query", "Exactly one SELECT and trusted GRAPH are required")
    triples, parameters = pattern_parts(graph_pattern(algebra, read))
    member_bound_by_triples(triples, parameters)
    profile_roles(triples, parameters)
    typed_filters(nodes)
    if read == "count":
        count_bindings(nodes)
    elif not {"Distinct", "OrderBy"} <= set(names) or _AGGREGATES & set(names):
        raise AdmissionError("guard", "unsupported_query", "Unsupported distinct member result shape")
