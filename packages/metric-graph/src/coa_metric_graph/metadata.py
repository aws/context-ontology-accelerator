# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Admit a coherent descriptive member-view query without executing it."""

from __future__ import annotations

import re
from typing import cast

from pyparsing import ParseBaseException
from rdflib import URIRef, Variable
from rdflib.plugins.sparql.parserutils import CompValue

from coa_metric_graph.models import AdmissionError, Metric
from coa_metric_graph.sparql_parsing import parse_query, translate


def reject_metadata(message: str) -> AdmissionError:
    """Build an explicit finite-profile metadata admission failure."""
    return AdmissionError("definition", "incoherent_metadata", message)


def node(value: object, name: str) -> dict[str, object]:
    """Require an exact parser/algebra node name."""
    if not isinstance(value, CompValue) or value.name != name:
        raise reject_metadata("Unsupported descriptive member query structure")
    return cast(dict[str, object], dict(value))


def parts(value: object) -> list[object]:
    """Read a graph group's explicit ordered syntax children."""
    group = node(value, "GroupGraphPatternSub")
    result = group.get("part")
    if set(group) != {"part"} or not isinstance(result, list):
        raise reject_metadata("Unsupported descriptive graph group")
    return cast(list[object], result)


def syntax_shape(query: object) -> None:
    """Require the complete SELECT DISTINCT / GRAPH / triple / FILTER template."""
    root = node(query, "SelectQuery")
    if set(root) != {"modifier", "projection", "where"} or root.get("modifier") != "DISTINCT":
        raise reject_metadata("Metadata requires one plain SELECT DISTINCT projection")
    projection = root.get("projection")
    if not isinstance(projection, list) or len(projection) != 1:
        raise reject_metadata("Metadata requires one member variable projection")
    projected = node(projection[0], "vars")
    if set(projected) != {"var"} or not isinstance(projected.get("var"), Variable):
        raise reject_metadata("Metadata requires a plain member variable projection")
    groups = parts(root.get("where"))
    if len(groups) != 1:
        raise reject_metadata("Metadata requires exactly one named GRAPH")
    graph = node(groups[0], "GraphGraphPattern")
    if set(graph) != {"term", "graph"}:
        raise reject_metadata("Unsupported descriptive GRAPH syntax")
    children = parts(graph.get("graph"))
    if len(children) != 2:
        raise reject_metadata("Metadata requires one triple and one FILTER IN")
    node(children[0], "TriplesBlock")
    node(children[1], "Filter")


def anchors(metrics: tuple[Metric, ...]) -> set[URIRef]:
    """Derive outgoing member anchors from every admitted metric AST."""
    result: set[URIRef] = set()
    for metric in metrics:
        outgoing = {
            URIRef(triple.predicate.value)
            for triple in metric.body.triples
            if triple.subject.kind == "variable" and triple.subject.value == metric.member
        }
        incoming = any(
            triple.object.kind == "variable" and triple.object.value == metric.member for triple in metric.body.triples
        )
        if not outgoing or incoming:
            raise reject_metadata("This member-view profile requires outgoing member anchors")
        result.update(outgoing)
    return result


def algebra_chain(value: object) -> dict[str, dict[str, object]]:
    """Require a single exact query chain, excluding joins and extra operations."""
    chain: dict[str, dict[str, object]] = {}
    current = value
    for name in ("SelectQuery", "Distinct", "Project", "Graph", "Filter", "BGP"):
        data = node(current, name)
        chain[name] = data
        current = data.get("p")
    return chain


def validate_members(chain: dict[str, dict[str, object]], expected_anchors: set[URIRef] | None, graph: str) -> None:
    """Compare projection, graph and the exact derived anchor set (None: a catalog with no segments has none)."""
    root = chain["SelectQuery"]
    projection = root.get("PV")
    if root.get("datasetClause") is not None or chain["Graph"].get("term") != URIRef(graph):
        raise reject_metadata("Metadata requests a different dataset or graph")
    triples = chain["BGP"].get("triples")
    if not isinstance(triples, list) or len(triples) != 1:
        raise reject_metadata("Metadata requires one variable triple")
    triple: object = triples[0]
    if not isinstance(triple, tuple) or len(triple) != 3 or not all(isinstance(term, Variable) for term in triple):
        raise reject_metadata("Metadata requires a variable member/predicate/object triple")
    member, predicate, target = triple
    if len({member, predicate, target}) != 3 or projection != [member]:
        raise reject_metadata("Metadata projection does not identify the triple's member")
    relation = node(chain["Filter"].get("expr"), "RelationalExpression")
    options = relation.get("other")
    if relation.get("op") != "IN" or relation.get("expr") != predicate or not isinstance(options, list):
        raise reject_metadata("Metadata requires FILTER IN on the triple's predicate")
    if not all(isinstance(option, URIRef) for option in options) or (
        expected_anchors is not None and set(options) != expected_anchors
    ):
        raise reject_metadata("Metadata anchors do not match all catalog member anchors")


def validate_metadata(source: str, metrics: tuple[Metric, ...], graph: str) -> None:
    """Parse complete descriptive metadata, check coherence, and retain its text."""
    bound_metadata_nesting(source)
    try:
        parsed = parse_query(source)
        if parsed[0]:
            raise reject_metadata("Metadata prefixes and base declarations are unsupported")
        syntax_shape(parsed[1])
        chain = algebra_chain(translate(parsed).algebra)
    except (ParseBaseException, ValueError, TypeError, KeyError, RecursionError) as error:
        if isinstance(error, AdmissionError):
            raise
        raise reject_metadata("Malformed descriptive member query") from error
    validate_members(chain, anchors(metrics) if metrics else None, graph)  # no segments: the member view is kept


def bound_metadata_nesting(source: str) -> None:
    """Reject nesting beyond the flat metadata template before recursive parsing."""
    # Consume complete IRI tokens before comments so fragment '#' stays within
    # its IRI. A comment consumes its entire line, including fake IRI delimiters.
    stripped = re.sub(r'<[^<>"{}|^`\x00-\x20]*>|#[^\r\n]*', "", source)
    parentheses = 0
    groups = 0
    for character in stripped:
        if character == "(":
            parentheses += 1
        elif character == ")":
            parentheses -= 1
        elif character == "{":
            groups += 1
        elif character == "}":
            groups -= 1
        if parentheses > 2 or groups > 2:
            raise reject_metadata("Descriptive query nesting exceeds the finite metadata template")
