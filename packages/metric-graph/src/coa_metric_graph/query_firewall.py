# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The execution layer's SPARQL firewall.

Just before submission, every final query must be read-only and stay inside the source's graph and predicate scope.
It shares no code with the metric guards, so neither layer relies on the other. Every node is checked, including the
operand of EXISTS and NOT EXISTS, which RDFLib may leave as parse-tree patterns: GraphGraphPattern is checked like
Graph and TriplesBlock like BGP, in the active graph. A node the firewall does not know fails closed. A query that
names a Neptune query hint is refused: the executor adds the only one, the server-side timeout.
"""

from __future__ import annotations

import re

from pyparsing import ParseBaseException
from rdflib import URIRef
from rdflib.plugins.sparql.parserutils import CompValue

from coa_metric_graph.models import AdmissionError, Source
from coa_metric_graph.sparql_parsing import parse_update, query_algebra

READ_ONLY = frozenset({"SelectQuery"})  # ASK is refused too
PARSE_ERRORS = (ParseBaseException, ValueError, TypeError, KeyError)
CHECKED = frozenset(  # the algebra and expression nodes whose operands the walk checks
    {"Project", "Distinct", "Reduced", "Slice", "OrderBy", "OrderCondition", "Filter", "Extend", "Graph", "BGP", "Join",
     "LeftJoin", "Minus", "Union", "Group", "AggregateJoin", "ToMultiSet", "values", "Function", "RelationalExpression",
     "ConditionalAndExpression", "ConditionalOrExpression", "UnaryNot", "UnaryMinus", "UnaryPlus", "AdditiveExpression",
     "MultiplicativeExpression", "GroupGraphPatternSub", "GroupOrUnionGraphPattern", "OptionalGraphPattern",
     "MinusGraphPattern", "TriplesBlock", "InlineData"}
)  # fmt: skip  # the last six: parse-tree patterns RDFLib leaves under EXISTS and NOT EXISTS
CHECKED_PREFIXES = ("Builtin_", "Aggregate_")
NEPTUNE_HINTS = "http://aws.amazon.com/neptune/vocab/v01/QueryHints#"
HINT_TEXT = re.compile(re.escape("aws.amazon.com/neptune/vocab"), re.IGNORECASE)


def graph_scope(message: str) -> AdmissionError:
    """Refuse a final query that reads outside the trusted graph."""
    return AdmissionError("guard", "graph_scope", message)


def unsupported(message: str) -> AdmissionError:
    """Refuse a final query that is not a read-only form."""
    return AdmissionError("guard", "unsupported_query", message)


def parsed(query: str) -> CompValue:
    """The translated algebra; an update form is unsupported, any other unparseable text is invalid."""
    try:
        algebra: CompValue = query_algebra(query)
        return algebra
    except PARSE_ERRORS as error:
        try:
            parse_update(query)
        except PARSE_ERRORS:
            raise AdmissionError("guard", "invalid_query", "The final query did not parse") from error
        raise unsupported("Only read-only queries are submitted") from error


def children(node: CompValue) -> list[object]:
    """Every operand of a node, in its entries and its attributes; a TriplesBlock's triples are checked by scoped.

    RDFLib stores a translated EXISTS pattern as an attribute and leaves the entry as the parse tree with its FILTERs
    removed, so both are walked.
    """
    if node.name == "TriplesBlock":
        return []
    entries = [item for key, item in node.items() if key != "_vars"]
    return entries + [item for key, item in vars(node).items() if not key.startswith("_")]


def block_triples(node: CompValue) -> list[tuple[object, ...]]:
    """A parse-tree TriplesBlock's triples; a path or any other form is refused."""
    triples: list[tuple[object, ...]] = []
    for entry in node.get("triples") or []:
        items = list(entry) if isinstance(entry, (list, tuple)) else []
        if not items or len(items) % 3:
            raise AdmissionError("guard", "predicate_scope", "A final query uses a pattern the firewall does not check")
        triples += [tuple(items[index : index + 3]) for index in range(0, len(items), 3)]
    return triples


def known(node: CompValue) -> None:
    """Refuse a node whose operands the firewall does not check."""
    if node.name not in CHECKED and not node.name.startswith(CHECKED_PREFIXES):
        raise unsupported(f"A final query uses an operator the firewall does not check ({node.name})")


def trusted_predicates(triples: list[tuple[object, ...]], source: Source) -> None:
    """Every predicate is a trusted IRI: no variable, path or untrusted predicate."""
    if any(not isinstance(triple[1], URIRef) or str(triple[1]) not in source.predicates for triple in triples):
        raise AdmissionError("guard", "predicate_scope", "A final query uses a predicate outside the source's scope")


def scoped(node: CompValue, source: Source, inside: bool) -> bool:
    """Check one node; return whether its operands are inside the trusted graph."""
    if node.name == "ServiceGraphPattern":
        raise graph_scope("A final query calls another service")
    if node.name in ("Graph", "GraphGraphPattern"):
        if node.get("term") != URIRef(source.graph):
            raise graph_scope("A final query reads another graph")
        return True
    if node.name in ("BGP", "TriplesBlock"):
        triples = block_triples(node) if node.name == "TriplesBlock" else [tuple(t) for t in node.get("triples") or []]
        if triples and not inside:
            raise graph_scope("A final query reads outside the trusted graph")
        trusted_predicates(triples, source)
    known(node)
    return inside


def iris(value: object) -> list[URIRef]:
    """Every IRI below a node, prefixed names expanded."""
    if isinstance(value, URIRef):
        return [value]
    if isinstance(value, CompValue):
        return [iri for item in [*value.values(), *vars(value).values()] for iri in iris(item)]
    if isinstance(value, (list, tuple, set, frozenset)):
        return [iri for item in value for iri in iris(item)]
    return []


def names_a_hint(query: str, algebra: CompValue) -> bool:
    """Whether the query names a Neptune query hint, in its text or in any IRI it expands."""
    return bool(HINT_TEXT.search(query)) or any(
        str(iri).lower().startswith(NEPTUNE_HINTS.lower()) for iri in iris(algebra)
    )


def walk(value: object, source: Source, inside: bool) -> None:
    """Check every operator below a node."""
    if isinstance(value, CompValue):
        inside = scoped(value, source, inside)
        for item in children(value):
            walk(item, source, inside)
    elif isinstance(value, (list, tuple)):
        for item in value:
            walk(item, source, inside)


def check_final_query(query: str, source: Source) -> None:
    """Refuse a final query that is not read-only or leaves the source's graph or predicate scope.

    A raw CR is refused first: SPARQL 1.1 ends a comment at CR or LF, RDFLib at LF only, so text after a CR in a
    comment would be hidden from this check and run by the engine. The compiler never emits one (strings escape it).
    """
    if "\r" in query:
        raise AdmissionError("guard", "invalid_query", "The final query contains a raw carriage return")
    algebra = parsed(query)
    if algebra.name not in READ_ONLY:
        raise unsupported("Only SELECT queries are submitted")
    if algebra.get("datasetClause"):
        raise graph_scope("A final query names its own dataset")
    if names_a_hint(query, algebra):
        raise unsupported("A final query names an engine query hint")
    walk(algebra.get("p"), source, inside=False)
