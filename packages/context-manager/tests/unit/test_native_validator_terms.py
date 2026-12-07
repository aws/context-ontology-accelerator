# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The native SPARQL validator: which vocabulary terms it checks, and its domain and range verdicts."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from coa_serve.tier2.sparql import native_validator
from coa_serve.tier2.sparql.native_validator import SAFE_URI_RE
from coa_serve.tier2.sparql.native_validator import NativeSPARQLValidator as SPARQLValidator
from rdflib import RDFS, XSD, Dataset, Namespace, URIRef

from .sparql_fakes import EX, graph_ask, graph_rows

pytestmark = pytest.mark.unit

_P = f"PREFIX ex: <{EX}>\n"


def test_the_safe_uri_regex_rejects_a_trailing_newline():
    # `\Z`, not `$`: `$` matches before a trailing newline, letting a newline-bearing IRI reach SPARQL interpolation.
    assert SAFE_URI_RE.match("https://example.org/ontology")
    assert not SAFE_URI_RE.match("https://example.org/ontology\n")
    assert not SAFE_URI_RE.match("https://example.org/o\ninjected")


def _make_graph_client(query_result):
    client = AsyncMock()
    client.query.return_value = query_result
    return client


_PATH_TERMS = {EX + p for p in ("hasGenreInterest", "aboutGenre", "hasNetworkAffinity", "ofNetwork")}


@pytest.mark.parametrize(
    ("sparql", "expected"),
    [
        pytest.param(
            _P + "SELECT ?g WHERE { ?h a ex:Household ; ex:hasGenreInterest ?a , ?b . ?a ex:aboutGenre ?g }",
            [EX + "Household", EX + "aboutGenre", EX + "hasGenreInterest"],
            id="predicates_and_type_classes",
        ),
        pytest.param(
            _P + "SELECT ?h WHERE { ?h ex:hasGenreAfinity ?a }", [EX + "hasGenreAfinity"], id="misspelt_prefixed_name"
        ),
        pytest.param(
            _P + "SELECT ?h WHERE { ?h ex:hasGenreInterest/ex:aboutGenre ?g "
            "FILTER NOT EXISTS { ?h ex:hasNetworkAffinity|^ex:ofNetwork ?n } }",
            _PATH_TERMS,
            id="paths_and_exists_bodies",
        ),
        pytest.param(
            _P + "SELECT ?x WHERE { VALUES ?t { ex:Genre ex:Network } ?x a ?t }",
            [EX + "Genre", EX + "Network"],
            id="classes_bound_by_values",
        ),
        pytest.param(
            _P + "SELECT ?a WHERE { <http://example.org/household/1> ex:hasGenreInterest ?a . "
            "?a ex:aboutGenre <http://example.org/genre/comedy> }",
            [EX + "aboutGenre", EX + "hasGenreInterest"],
            id="instances_are_data_not_checked",
        ),
        pytest.param(
            _P + "SELECT ?l WHERE { ?g a <http://www.w3.org/2002/07/owl#Class> ; "
            "<http://www.w3.org/2000/01/rdf-schema#label> ?l ; <http://xmlns.com/foaf/0.1/name> ?n ; "
            "<http://purl.org/dc/elements/1.1/title> ?t ; ex:genreLabel ?gl }",
            [EX + "genreLabel"],
            id="excludes_standard_vocabularies",
        ),
        pytest.param(
            "PREFIX ex: <http://example.org/> SELECT ?x WHERE { ?x <http://example.org/> ?y ; "
            "<urn:coa:vocab#governedMetricFor> ?m ; ex:aboutGenre ?g }",
            ["http://example.org/aboutGenre"],
            id="excludes_bare_namespaces_and_non_http",
        ),
        pytest.param("", [], id="empty_query"),
        pytest.param("SELECT ?x WHERE { ?x ?p ?o }", [], id="no_fixed_terms"),
    ],
)
def test_vocabulary_iris(sparql, expected):
    iris = SPARQLValidator(graph_client=AsyncMock())._vocabulary_iris(sparql)
    assert (set(iris) if isinstance(expected, set) else iris) == expected


_MISSPELT = _P + "SELECT ?h WHERE { ?h a ex:Household ; ex:hasGenreAfinity ?a }"


class TestVocabularyCheck:
    async def test_a_misspelt_prefixed_predicate_is_rejected_by_name(self):
        client = _make_graph_client([{"found": "1", "iris": EX + "Household"}])
        result = await SPARQLValidator(client).validate(_MISSPELT, "demo")
        assert result.valid is False
        assert f"<{EX}hasGenreAfinity>" in result.error and f"<{EX}Household>" not in result.error

    async def test_without_the_found_iris_the_rejection_stays_generic(self):
        result = await SPARQLValidator(_make_graph_client([{"found": "1"}])).validate(_MISSPELT, "demo")
        assert result.error == "URI not found in ontology"

    async def test_one_batched_query_asks_for_the_vocabulary_only(self):
        client = _make_graph_client([{"found": "2"}])
        sparql = _P + (
            "SELECT ?a WHERE { <http://example.org/household/1> ex:hasGenreInterest ?a . ?a ex:aboutGenre ?g }"
        )
        assert (await SPARQLValidator(client).validate(sparql, "demo")).valid
        assert client.query.await_count == 1
        query = client.query.await_args.args[0]
        assert f"<{EX}hasGenreInterest>" in query and f"<{EX}aboutGenre>" in query
        assert "household/1" not in query  # an instance is data, not ontology

    async def test_past_the_cap_the_rest_is_logged_not_checked(self, monkeypatch):
        monkeypatch.setattr(native_validator, "_MAX_TERMS_CHECKED", 2)
        logged = []
        monkeypatch.setattr(native_validator.logger, "info", lambda event, **kw: logged.append((event, kw)))
        client = _make_graph_client([{"found": "2"}])
        sparql = _P + "SELECT ?g WHERE { ?h ex:p1 ?a . ?a ex:p2 ?b . ?b ex:p3 ?g }"
        assert (await SPARQLValidator(client).validate(sparql, "demo")).valid
        assert (
            "uri_check_capped",
            {"namespace": "demo", "total": 3, "checked": 2, "unchecked": [EX + "p3"]},
        ) in logged


class TestTypedPropertyUses:
    @pytest.mark.parametrize(
        ("body", "pairs"),
        [
            pytest.param(
                "?h a ex:Household ; ex:hasGenreInterest ?a , ?b ; ex:hhSize ?n",
                {(EX + "Household", EX + "hasGenreInterest"), (EX + "Household", EX + "hhSize")},
                id="after_semicolon_and_comma",
            ),
            pytest.param(
                "?h a ex:Household OPTIONAL { ?h ex:hhSize ?n } FILTER EXISTS { ?h ex:hasGenreInterest ?a } "
                "OPTIONAL { ?a a ex:GenreInterest } ?a ex:aboutGenre ?g",
                {(EX + "Household", EX + "hhSize"), (EX + "Household", EX + "hasGenreInterest")},
                id="type_applies_into_optional_and_exists_not_out",
            ),
            # "Households that are not labelled as a network": the use the query excludes is no mismatch.
            pytest.param("?h a ex:Household FILTER NOT EXISTS { ?h ex:networkLabel ?l }", set(), id="not_exists"),
            pytest.param("?h a ex:Household FILTER(!EXISTS { ?h ex:networkLabel ?l })", set(), id="not_bang_exists"),
            pytest.param("?h a ex:Household MINUS { ?h ex:networkLabel ?l }", set(), id="minus"),
            pytest.param("{ ?x a ex:Genre } UNION { ?x ex:networkLabel ?l }", set(), id="other_union_branch"),
            pytest.param("?x a ex:Genre , ex:Concept ; ex:genreLabel ?l", set(), id="two_classes_skipped"),
            pytest.param(
                "?x a ex:Genre . { SELECT ?y WHERE { ?x ex:networkLabel ?y } }", set(), id="subquery_own_variables"
            ),
        ],
    )
    def test_typed_property_uses(self, body, pairs):
        sparql = _P + f"SELECT * WHERE {{ {body} }}"
        assert set(SPARQLValidator(AsyncMock())._extract_typed_property_uses(sparql)) == pairs

    async def test_a_mismatch_after_a_semicolon_remains_a_refusal(self):
        client = AsyncMock()
        client.query.side_effect = [
            [{"found": "2"}],  # both terms exist
            [{"p": EX + "networkLabel", "d": EX + "Network"}],  # declared domains
            [{"c": EX + "Genre", "sup": EX + "Genre"}, {"c": EX + "Genre", "sup": EX + "Concept"}],
            [],  # Concept has no superclass in any graph
        ]
        sparql = _P + "SELECT ?l WHERE { ?g a ex:Genre ; ex:networkLabel ?l }"
        result = await SPARQLValidator(client).validate(sparql, "demo")
        assert result.valid is False and "domain mismatch" in result.error
        assert f"<{EX}networkLabel>" in result.error and f"<{EX}Genre>" in result.error


class TestBatchedDomainCheck:
    _PAIRS = [(EX + "Genre", EX + "genreLabel"), (EX + "Genre", EX + "networkLabel"), (EX + "Genre", EX + "x")]

    async def test_verdicts_follow_the_declared_domains_and_superclasses(self):
        client = AsyncMock()
        client.query.side_effect = [
            [
                {"p": EX + "genreLabel", "d": EX + "Concept"},
                {"p": EX + "networkLabel", "d": EX + "Network"},
            ],
            [{"c": EX + "Genre", "sup": EX + "Concept"}],
            [],
        ]
        verdicts = await SPARQLValidator(client)._domain_verdicts(self._PAIRS, "demo", None)
        assert list(verdicts.values()) == [True, False, None]  # superclass domain, other domain, none declared
        domains, supers, more = (c.args[0] for c in client.query.await_args_list)
        assert "VALUES ?p" in domains and all(f"<{p}>" in domains for _, p in self._PAIRS)
        assert "VALUES ?c" in supers and "subClassOf>*" in supers
        assert f"<{EX}Concept>" in more  # the closure continues from what it reached (another module's graph)

    async def test_no_declared_domain_skips_the_superclass_query(self):
        client = _make_graph_client([])
        verdicts = await SPARQLValidator(client)._domain_verdicts(self._PAIRS, "demo", None)
        assert set(verdicts.values()) == {None} and client.query.await_count == 1


_TEMPLATE = "https://ontology-workbench.local/{namespace}"
_MARKED = "https://ontology-workbench.local/demo/core"


def _schema_client() -> AsyncMock:
    """A marked module and an unmarked one that only the full-prefix recheck reads."""
    ds = Dataset()
    core, extra = ds.graph(URIRef(_MARKED)), ds.graph(URIRef("https://ontology-workbench.local/demo/extra"))
    ex = Namespace(EX)
    core.add((ex.amount, RDFS.domain, ex.Order))
    core.add((ex.amount, RDFS.range, XSD.decimal))
    core.add((ex.Order, RDFS.subClassOf, ex.Record))
    extra.add((ex.legacy, RDFS.range, XSD.string))
    core.add((ex.mixed, RDFS.range, XSD.decimal))
    extra.add((ex.mixed, RDFS.range, XSD.string))
    init = {"rdfs": RDFS}
    client = AsyncMock()
    client.query.side_effect = lambda q: graph_rows(ds, q, initNs=init)
    client.ask.side_effect = lambda q: graph_ask(ds, q, initNs=init)
    return client


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ('?o a ex:Order . ?o ex:amount "5"^^xsd:decimal', None),
        ('?o a ex:Order . ?o ex:amount "5"^^xsd:integer', None),  # a subtype of the declared range
        ('?o a ex:Order . ?o ex:amount "five"^^xsd:string', "Literal type incompatible with property range"),
        ('?o a ex:Order . ?o ex:note "five"^^xsd:string', None),  # no declared range
        ('?o a ex:Order . ?o ex:legacy "5"^^xsd:integer', None),  # a range only in an unmarked graph is not read
        ('?o a ex:Order . ?o ex:mixed "five"^^xsd:string', None),  # the full-prefix recheck finds the other range
        ('?o ex:amount "five"^^xsd:string', None),  # no typed use: the range is not checked
        ('?o a ex:Record . ?o ex:amount "5"^^xsd:decimal', f"Property <{EX}amount> used on incompatible class"),
    ],
    ids=[
        "decimal_in_range",
        "integer_subtype_of_range",
        "string_out_of_range",
        "no_declared_range",
        "unmarked_graph_range_not_read",
        "full_prefix_recheck_other_range",
        "untyped_use_not_checked",
        "incompatible_class",
    ],
)
async def test_domain_and_range_verdicts(body, error):
    sparql = f"{_P}PREFIX xsd: <{XSD}>\nSELECT ?o WHERE {{ {body} }}"
    validator = SPARQLValidator(_schema_client(), _TEMPLATE)
    result = await validator._validate_domain_range(sparql, "demo", [_MARKED])
    assert result.valid is (error is None)
    assert (result.error or "").startswith(error or "")
