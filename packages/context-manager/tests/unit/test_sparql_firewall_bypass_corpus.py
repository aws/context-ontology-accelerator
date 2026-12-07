# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SPARQLFirewall bypass corpus: each attempt is refused with and without the server timeout.

The timeout hint is added last (F6) and nests a whole-group subquery; that nesting must not hide a federated call,
another graph, a denied predicate or a missing bound.
"""

from __future__ import annotations

import pytest
from coa_serve.tier2.sparql.firewall import SPARQLFirewall, UnsafeSPARQLError
from rdflib import URIRef, Variable
from rdflib.paths import Path
from rdflib.plugins.sparql import prepareQuery
from rdflib.plugins.sparql.parserutils import CompValue

pytestmark = pytest.mark.unit

_G = "https://example.test/ns/acme/data"
_HINTS = "http://aws.amazon.com/neptune/vocab/v01/QueryHints#"
_A = "https://example.test/p/a"
_B = "https://example.test/p/b"
_SECRET = "https://example.test/p/secret"
_DENIED = frozenset({_SECRET})
_TIMEOUTS = [None, 7000]
_GRAPHS = [None, _G]


def _check(sparql: str, **kwargs):
    return SPARQLFirewall(default_max_results=1000).check(sparql, **kwargs)


def _in_subselect(body: str) -> str:
    return f"SELECT * WHERE {{ SELECT ?s WHERE {{ {body} }} }}"


def _shapes(body: str) -> list[str]:
    return [
        f"SELECT ?s WHERE {{ {body} }}",
        f"SELECT ?s WHERE {{ ?s <{_A}> ?o OPTIONAL {{ {body} }} }}",
        f"SELECT ?s WHERE {{ ?s <{_A}> ?o MINUS {{ {body} }} }}",
        f"SELECT ?s WHERE {{ ?s <{_A}> ?o FILTER EXISTS {{ {body} }} }}",
        f"SELECT ?s WHERE {{ ?s <{_A}> ?o FILTER NOT EXISTS {{ {body} }} }}",
        f"SELECT ?s WHERE {{ {{ ?s <{_A}> ?o }} UNION {{ {body} }} }}",
        _in_subselect(body),
        f"SELECT * WHERE {{ SELECT ?s WHERE {{ {{ SELECT ?s WHERE {{ {body} }} }} }} }}",
        f"ASK {{ SELECT ?s WHERE {{ {body} }} }}",
        f"CONSTRUCT {{ ?s <{_A}> ?o }} WHERE {{ SELECT ?s ?o WHERE {{ {body} }} }}",
    ]


def _refused(sparql: str, **kwargs) -> None:
    for timeout in _TIMEOUTS:
        with pytest.raises(UnsafeSPARQLError):
            _check(sparql, query_timeout_ms=timeout, **kwargs)


_SERVICES = [
    "SERVICE <http://x.test/> { ?s ?p ?o }",
    "service <http://x.test/> { ?s ?p ?o }",
    "SeRvIcE <http://x.test/> { ?s ?p ?o }",
    "SERVICE SILENT <http://x.test/> { ?s ?p ?o }",
    "SERVICE ?endpoint { ?s ?p ?o }",
    "SERVICE <x:> { ?s ?p ?o }",
    "SERVICE <http://x.test/#> { ?s ?p ?o }",
    "SERVICE\t\n <http://x.test/>{?s ?p ?o}",
    "SERVICE<http://x.test/>{?s ?p ?o}",
    "SERVICE # a comment between the keyword and its endpoint\n <http://x.test/> { ?s ?p ?o }",
    "?s <https://example.test/p/a> ?o.SERVICE <http://x.test/> { ?s ?p ?o }",
    "\\u0053ERVICE <http://x.test/> { ?s ?p ?o }",
    "SERVIC\\u0045 <http://x.test/> { ?s ?p ?o }",
    "\\U00000053ERVICE <http://x.test/> { ?s ?p ?o }",
    "SERVICE <http://x.test/> { SERVICE <http://y.test/> { ?s ?p ?o } }",
    "SERVICE <http\\u003a//x.test/> { ?s ?p ?o }",
]


@pytest.mark.parametrize(
    ("sparql", "named_graph"),
    [
        ("PREFIX ex: <http://x.test/> SELECT * WHERE { SELECT ?s WHERE { SERVICE ex:sparql { ?s ?p ?o } } }", None),
        ("PREFIX : <http://x.test/> SELECT * WHERE { SELECT ?s WHERE { SERVICE :sparql { ?s ?p ?o } } }", None),
        ("PREFIX ns: <https://example.test/ns/acme/> " + _in_subselect(f"GRAPH ns:data {{ ?s <{_A}> ?o }}"), _G),
        (f"SELECT * WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} # }}\n }} SERVICE <http://x.test/> {{ }}", _G),
        (f"SELECT * WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> <https://example.test/#> }} }} SERVICE <x:> {{ }}", _G),
        (f"SELECT * WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} }} LIMIT 1 #\n LIMIT 99999", _G),
    ],
)
def test_a_prefixed_name_or_comment_cannot_smuggle_a_service_or_graph(sparql, named_graph):
    _refused(sparql, named_graph=named_graph)


class TestFederation:
    @pytest.mark.parametrize("service", _SERVICES)
    @pytest.mark.parametrize("named_graph", _GRAPHS)
    def test_every_service_spelling_is_refused_wherever_it_is_placed(self, service, named_graph):
        for sparql in _shapes(service):
            _refused(sparql, named_graph=named_graph)

    @pytest.mark.parametrize(
        "sparql",
        [
            _in_subselect(f'?s <{_A}> "SERVICE <http://x.test/> {{ ?s ?p ?o }}"'),
            _in_subselect(f"?s <{_A}> '''line one\nSERVICE <http://x.test/> {{ }}\n'''"),
            _in_subselect(f"?s <{_A}> <https://example.test/service#SERVICE>"),
            _in_subselect(f"?s <{_A}> ?o # SERVICE <http://x.test/> {{ ?s ?p ?o }}\n"),
        ],
    )
    @pytest.mark.parametrize("timeout", _TIMEOUTS)
    def test_the_word_in_a_literal_iri_or_comment_is_admitted_and_never_executed_as_a_service(self, sparql, timeout):
        safe = _check(sparql, named_graph=_G, query_timeout_ms=timeout)
        assert not [n for n in _nodes(prepareQuery(safe.sparql).algebra) if n.name == "ServiceGraphPattern"]
        assert "# SERVICE" not in safe.sparql  # a comment never reaches the engine


class TestGraphScope:
    @pytest.mark.parametrize(
        "body",
        [
            f"GRAPH ?g {{ ?s <{_A}> ?o }}",
            f"GRAPH <{_G}#> {{ ?s <{_A}> ?o }}",
            f"GRAPH <{_G.upper()}> {{ ?s <{_A}> ?o }}",
            f"GRAPH <{_G}/> {{ ?s <{_A}> ?o }}",
            f"GRAPH <https://example.test/ns/other/data> {{ ?s <{_A}> ?o }}",
            f"GRAPH <{_G}> {{ GRAPH ?g {{ ?s <{_A}> ?o }} }}",
            f"graph ?g {{ ?s <{_A}> ?o }}",
            f"\\u0047RAPH ?g {{ ?s <{_A}> ?o }}",
        ],
    )
    @pytest.mark.parametrize("named_graph", _GRAPHS)
    def test_a_graph_other_than_the_sources_is_refused_wherever_it_is_placed(self, body, named_graph):
        for sparql in _shapes(body):
            _refused(sparql, named_graph=named_graph)

    @pytest.mark.parametrize(
        "sparql",
        [
            f"SELECT * FROM <{_G}> WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} }}",
            f"SELECT * FROM NAMED <{_G}> WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} }}",
            f"SELECT * FROM <https://example.test/ns/other/data> WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} }}",
            f"SELECT * WHERE {{ SELECT ?s FROM <{_G}> WHERE {{ ?s <{_A}> ?o }} }}",
            f"SELECT * WHERE {{ SELECT ?s FROM NAMED <{_G}> WHERE {{ ?s <{_A}> ?o }} }}",
            f"ASK FROM <{_G}> {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} }}",
            f"CONSTRUCT {{ ?s <{_A}> ?o }} FROM <{_G}> WHERE {{ SELECT ?s ?o WHERE {{ ?s <{_A}> ?o }} }}",
            f"SELECT * from <{_G}> WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} }}",
        ],
    )
    @pytest.mark.parametrize("named_graph", _GRAPHS)
    def test_a_caller_written_dataset_clause_is_refused_at_any_depth(self, sparql, named_graph):
        _refused(sparql, named_graph=named_graph)

    @pytest.mark.parametrize("timeout", _TIMEOUTS)
    def test_the_sources_own_graph_inside_a_whole_group_subquery_is_scoped_once(self, timeout):
        safe = _check(_in_subselect(f"GRAPH <{_G}> {{ ?s <{_A}> ?o }}"), named_graph=_G, query_timeout_ms=timeout)
        dataset = prepareQuery(safe.sparql).algebra["datasetClause"]
        clauses = {(kind, str(clause[kind])) for clause in dataset for kind in ("default", "named") if kind in clause}
        assert clauses == {("default", _G), ("named", _G)}
        assert len(dataset) == 2


_DENIED_SPELLINGS = [
    f"?s <{_SECRET}> ?o",
    f"?s ^<{_SECRET}> ?o",
    f"?s <{_A}>/<{_SECRET}> ?o",
    f"?s <{_A}>|<{_SECRET}> ?o",
    f"?s (<{_A}>|<{_SECRET}>)* ?o",
    f"?s <{_SECRET}>+ ?o",
    f"?s <{_SECRET}>? ?o",
    f"?s (<{_SECRET}>) ?o",
    f"?s ^(<{_A}>/<{_SECRET}>) ?o",
    f"?s !<{_A}> ?o",
    f"?s !(<{_A}>|^<{_B}>) ?o",
    f"?s (<{_A}>|!<{_A}>)* ?o",
    "?s !(<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>) ?o",
    "?s ?p ?o",
    f"VALUES ?p {{ <{_SECRET}> }} ?s ?p ?o",
    f"BIND(<{_SECRET}> AS ?p) ?s ?p ?o",
    f"?s <{_A}> ?o FILTER(?o = <{_SECRET}>)",
    f"?s <{_A}> ?o ; <{_SECRET}> ?x",
    f"?s <{_A}> ?o , ?x . ?x <{_SECRET}> ?y",
    f"?s <{_A}> [ <{_SECRET}> ?y ]",
    f"GRAPH <{_G}> {{ ?s <{_SECRET}> ?o }}",
    f"{{ SELECT ?s WHERE {{ ?s <{_SECRET}> ?o }} LIMIT 1 }}",
]


class TestDeniedPredicates:
    @pytest.mark.parametrize("body", _DENIED_SPELLINGS)
    def test_a_denied_predicate_is_refused_wherever_it_is_placed(self, body):
        for sparql in _shapes(body):
            _refused(sparql, named_graph=_G, denied_predicates=_DENIED)

    @pytest.mark.parametrize(
        "prologue,name",
        [
            ("PREFIX ex: <https://example.test/p/>", "ex:secret"),
            ("PREFIX : <https://example.test/p/>", ":secret"),
            ("PREFIX ex: <https://example.test/p/sec>", "ex:ret"),
            ("PREFIX ex: <https://example.test/>", "ex:p\\/secret"),
            ("PREFIX ex: <https://example.test/p/> PREFIX EX: <https://example.test/q/>", "ex:secret"),
            ("PREFIX ex: <https://example.test/q/> PREFIX ex: <https://example.test/p/>", "ex:secret"),
            ("BASE <https://example.test/p/>", "<secret>"),
            ("", "<https://example.test/p/x/../secret>"),
            ("", "<https://example.test/p/\\u0073ecret>"),
        ],
    )
    def test_a_prefixed_relative_or_escaped_spelling_of_a_denied_predicate_is_refused(self, prologue, name):
        for sparql in _shapes(f"?s {name} ?o"):
            _refused(f"{prologue} {sparql}", named_graph=_G, denied_predicates=_DENIED)

    @pytest.mark.parametrize("sparql", _shapes(f"?s <{_A}> ?x . ?x <{_B}> ?o"))
    @pytest.mark.parametrize("named_graph", _GRAPHS)
    def test_after_the_hint_the_executed_query_still_names_no_denied_predicate(self, sparql, named_graph):
        # F7 runs before the hint; the executed text, hint and all, must still pass it.
        safe = _check(sparql, named_graph=named_graph, query_timeout_ms=7000, denied_predicates=_DENIED)
        predicates = _predicates(prepareQuery(safe.sparql).algebra)
        assert predicates - {URIRef(_HINTS + "queryTimeout")} <= {URIRef(_A), URIRef(_B)}
        assert URIRef(_HINTS + "queryTimeout") in predicates
        assert not any(isinstance(p, (Variable, Path)) for p in predicates)


class TestBoundAndValues:
    @pytest.mark.parametrize(
        "sparql",
        [
            _in_subselect(f"?s <{_A}> ?o") + " LIMIT 1000000",
            f"SELECT * WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} LIMIT 1 }}",
            f"SELECT * WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} LIMIT 1 }} LIMIT 99999",
            f"SELECT * WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} }} VALUES ?s {{ <https://example.test/e/1> }}",
            f"SELECT * WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} VALUES ?s {{ <https://example.test/e/1> }} }}",
            _in_subselect(f"?s <{_A}> ?o") + " LIMIT 5 VALUES ?s { <https://example.test/e/1> }",
            f"SELECT * WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} }} OFFSET 10",
        ],
    )
    @pytest.mark.parametrize("named_graph", _GRAPHS)
    def test_a_whole_group_subquery_is_bounded_at_the_top_after_the_hint(self, sparql, named_graph):
        for timeout in _TIMEOUTS:
            safe = _check(sparql, named_graph=named_graph, query_timeout_ms=timeout, max_results=50)
            algebra = prepareQuery(safe.sparql).algebra
            assert algebra["p"].name == "Slice" and int(algebra["p"]["length"]) <= 50

    @pytest.mark.parametrize(
        "values",
        [
            "VALUES ?s { <https://example.test/e/1> } SERVICE <http://x.test/> { ?s ?p ?o }",
            f'VALUES ?l {{ "x" }} ?s <{_SECRET}> ?l',
            f"VALUES (?s ?p) {{ (<https://example.test/e/1> <{_SECRET}>) }} ?s ?p ?o",
            "VALUES ?g { <https://example.test/ns/other/data> } GRAPH ?g { ?s ?p ?o }",
        ],
    )
    def test_a_values_block_cannot_carry_a_service_graph_or_denied_predicate(self, values):
        for sparql in _shapes(values):
            _refused(sparql, named_graph=_G, denied_predicates=_DENIED)


class TestBracesAndCommentsInTheWrappedSubquery:
    @pytest.mark.parametrize(
        "body",
        [
            f'?s <{_A}> "}}"',
            f'?s <{_A}> "{{"',
            f"?s <{_A}> '}} }} {{'",
            f'?s <{_A}> """}}\n}}"""',
            f'?s <{_A}> ?o FILTER(?o != "}} SERVICE <http://x.test/> {{")',
            f"?s <{_A}> ?o # }} }}\n",
            f"?s <{_A}> <https://example.test/e/x#}}>",
        ],
    )
    @pytest.mark.parametrize("named_graph", _GRAPHS)
    def test_a_brace_inside_a_literal_or_comment_keeps_the_subquery_whole(self, body, named_graph):
        sparql = _in_subselect(body)
        try:
            plain = _check(sparql, named_graph=named_graph)
        except UnsafeSPARQLError:
            _refused(sparql, named_graph=named_graph)
            return
        hinted = _check(sparql, named_graph=named_graph, query_timeout_ms=7000)
        assert _patterns(hinted.sparql) == _patterns(plain.sparql)
        assert "SERVICE" not in [n.name for n in _nodes(prepareQuery(hinted.sparql).algebra)]

    @pytest.mark.parametrize("timeout", _TIMEOUTS)
    def test_a_comment_ended_by_a_carriage_return_is_cut_with_what_follows_it(self, timeout):
        # SPARQL ends a comment at CR as well as LF; the firewall cuts to LF, so nothing after the CR is executed.
        sparql = f"SELECT * WHERE {{ SELECT ?s WHERE {{ ?s <{_A}> ?o }} }} #\rSERVICE <http://x.test/> {{ }}"
        try:
            safe = _check(sparql, named_graph=_G, query_timeout_ms=timeout)
        except UnsafeSPARQLError:
            return
        assert "SERVICE" not in safe.sparql and "\r" not in safe.sparql and "# " not in safe.sparql


class TestEngineHints:
    @pytest.mark.parametrize(
        "body",
        [
            f"<{_HINTS}Query> <{_HINTS}queryTimeout> 999999 . ?s <{_A}> ?o",
            f"?s <{_A}> ?o . <{_HINTS}Group> <{_HINTS}joinOrder> 'Ordered'",
            f"?s <{_A}> <{_HINTS}Query>",
            f"?s <{_A}> ?o FILTER(?o = <{_HINTS}Query>)",
        ],
    )
    def test_a_hint_of_the_caller_is_refused_inside_the_wrapped_subquery(self, body):
        for sparql in _shapes(body):
            _refused(sparql, named_graph=_G)

    @pytest.mark.parametrize("named_graph", _GRAPHS)
    def test_the_only_hint_executed_is_ours(self, named_graph):
        for sparql in _shapes(f"?s <{_A}> ?o"):
            safe = _check(sparql, named_graph=named_graph, query_timeout_ms=7000)
            assert safe.sparql.count(_HINTS) == 2
            assert f"<{_HINTS}queryTimeout> 7000 ." in safe.sparql


def _nodes(root) -> list[CompValue]:
    seen, out, stack = set(), [], [root]
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, CompValue):
            out.append(node)
            stack.extend(node.values())
            stack.extend(v for k, v in vars(node).items() if k != "name")
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return out


def _predicates(algebra) -> set:
    found = set()
    for node in _nodes(algebra):
        for triple in node.get("triples") or [] if node.name == "BGP" else []:
            found.add(triple[1])
    return found


def _patterns(sparql: str) -> tuple[list[str], list[str]]:
    # the query's triples (but the hint's) and filters: what the wrapper must keep exactly
    nodes = _nodes(prepareQuery(sparql).algebra)
    triples = sorted(repr(t) for n in nodes if n.name == "BGP" for t in n["triples"] if _HINTS not in str(t[1]))
    return triples, sorted(repr(n["expr"]) for n in nodes if n.name == "Filter")
