# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A namespace published as several modules (core, taxonomy, derived), each term's triples in its own named graph.

Cross-module links (object properties joining core and taxonomy classes, a taxonomy class with a core superclass)
are invisible to a query that puts its whole body in one ``GRAPH`` block.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.query_utils import graph_scoped_body, namespace_graph_prefix
from coa_serve.tier2.ontop.tbox_context import _IS_MAPPED_IRI
from coa_serve.tier2.ontop.types import VectorHit
from coa_serve.tier2.sparql import native_validator
from coa_serve.tier2.sparql.native_context import NativeTBoxContextBuilder as TBoxContextBuilder
from coa_serve.tier2.sparql.native_context import object_properties_sparql
from coa_serve.tier2.sparql.native_validator import NativeSPARQLValidator as SPARQLValidator
from coa_serve.tier2.sparql.nl_to_sparql import NativeNLtoSPARQL
from coa_serve.tier2.sparql.query_rules import check
from rdflib import Dataset, Literal, Namespace, URIRef
from rdflib.namespace import OWL, RDF, RDFS, XSD

pytestmark = pytest.mark.unit

_TEMPLATE = "https://ontology-workbench.local/{namespace}"
_NS = "ns-modules"
_PREFIX = namespace_graph_prefix(_TEMPLATE, _NS)
EX = Namespace("http://example.org/ontology#")
_BACKEND = URIRef(_IS_MAPPED_IRI.replace("isMapped", "queryBackend"))

# module -> classes (name, superclass), object properties (name, domain, range), datatype properties (name, domain)
_MODULES: dict[str, dict[str, list[tuple[str, ...]]]] = {
    "core": {
        "classes": [("Housemate", ""), ("Individual", ""), ("Device", ""), ("Concept", "")],
        "objects": [("hasResident", "Housemate", "Individual"), ("hasDevice", "Housemate", "Device")],
        "data": [("occupantCount", "Housemate")],
    },
    "taxonomy": {
        "classes": [("Genre", "Concept"), ("Network", "Concept")],
        "objects": [],
        "data": [("genreLabel", "Genre"), ("networkLabel", "Network")],
    },
    "derived": {
        "classes": [("Affinity", ""), ("GenreInterest", "Affinity"), ("NetworkAffinity", "Affinity")],
        "objects": [
            ("hasGenreInterest", "Housemate", "GenreInterest"),
            ("aboutGenre", "GenreInterest", "Genre"),
            ("hasNetworkAffinity", "Housemate", "NetworkAffinity"),
            ("forNetwork", "NetworkAffinity", "Network"),
        ],
        "data": [("interestLevel", "Affinity"), ("affinityCount", "Housemate")],
    },
}
_CROSS_MODULE = {"hasGenreInterest", "aboutGenre", "hasNetworkAffinity", "forNetwork"}


def _dataset() -> Dataset:
    ds = Dataset()
    for module, terms in _MODULES.items():
        g = ds.graph(URIRef(f"{_PREFIX}{module}"))
        g.add((URIRef(f"http://example.org/{module}"), RDF.type, OWL.Ontology))
        for name, parent in terms["classes"]:
            g.add((EX[name], RDF.type, OWL.Class))
            g.add((EX[name], RDFS.label, Literal(name)))
            g.add((EX[name], URIRef(_IS_MAPPED_IRI), Literal(True)))
            g.add((EX[name], _BACKEND, Literal(StructuredBackend.RDF_SPARQL.value)))
            if parent:
                g.add((EX[name], RDFS.subClassOf, EX[parent]))
        for name, domain, rng in terms["objects"]:
            g.add((EX[name], RDF.type, OWL.ObjectProperty))
            g.add((EX[name], RDFS.label, Literal(name)))
            g.add((EX[name], RDFS.domain, EX[domain]))
            g.add((EX[name], RDFS.range, EX[rng]))
        for name, domain in terms["data"]:
            g.add((EX[name], RDF.type, OWL.DatatypeProperty))
            g.add((EX[name], RDFS.label, Literal(name)))
            g.add((EX[name], RDFS.domain, EX[domain]))
            g.add((EX[name], RDFS.range, XSD.string))
    return ds


_GRAPHS = [f"{_PREFIX}{m}" for m in _MODULES]


class _Client:
    def __init__(self, ds: Dataset) -> None:
        self.ds = ds

    async def query(self, sparql: str) -> list[dict[str, Any]]:
        return [{k: str(v) for k, v in row.asdict().items()} for row in self.ds.query(sparql)]

    async def ask(self, sparql: str) -> bool:
        return bool(self.ds.query(sparql).askAnswer)


def _edges(sparql: str, ds: Dataset | None = None) -> set[str]:
    return {str(r["op"]).rsplit("#", 1)[-1] for r in (ds or _dataset()).query(sparql)}


def _gated(graphs: list[str] | None) -> str:
    return object_properties_sparql(
        _PREFIX,
        limit=100,
        mapped_gate_iri=_IS_MAPPED_IRI,
        graph_iris=graphs,
        query_backend=StructuredBackend.RDF_SPARQL,
    )


def test_physical_places_each_edge_where_the_mapping_puts_it_and_binds_the_table_names() -> None:
    plain = object_properties_sparql(_PREFIX, limit=100, graph_iris=_GRAPHS)
    physical = object_properties_sparql(_PREFIX, limit=100, graph_iris=_GRAPHS, physical=True)
    assert "?domainName" not in plain and "mappedDomain" not in plain
    assert "?domainName ?rangeName" in physical
    assert "mappedDomain" in physical and "mappedRange" in physical and "physicalName" in physical
    assert _edges(physical) == _ALL_EDGES  # an edge the mapping does not move is placed as it was declared


_CONCEPT = [(EX.conceptCode, RDFS.domain, EX.Concept)]
_ROOT = [(EX.Concept, RDFS.subClassOf, EX.Root), (EX.rootCode, RDFS.domain, EX.Root)]
_ALL_EDGES = {name for terms in _MODULES.values() for name, *_ in terms["objects"]}


async def test_native_translator_uses_the_module_aware_context_builder():
    translator = NativeNLtoSPARQL(_Client(_dataset()), AsyncMock(), graph_uri_template=_TEMPLATE)
    context = await translator._tbox_builder.build([], _NS, backend=StructuredBackend.RDF_SPARQL)
    assert str(EX.affinityCount) in {prop["uri"] for prop in context.properties}
    assert set(path["uri"] for path in context.object_properties) >= {str(EX[name]) for name in _CROSS_MODULE}


class TestJoinPaths:
    @pytest.mark.parametrize("graphs", [_GRAPHS, None])  # resolved graphs, and the prefix-filter fallback
    def test_every_cross_module_join_path_is_returned(self, graphs) -> None:
        assert _edges(_gated(graphs)) == _ALL_EDGES

    def test_one_graph_block_around_the_whole_body_loses_them(self) -> None:
        # The former query shape, kept here as the measured regression.
        body = """?op a owl:ObjectProperty . ?op rdfs:domain ?domain . ?op rdfs:range ?range .
            ?domain rdfs:label ?domainLabel . ?range rdfs:label ?rangeLabel ."""
        sparql = (
            "PREFIX owl: <http://www.w3.org/2002/07/owl#> PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
            f"SELECT ?op WHERE {{ {graph_scoped_body(body, _PREFIX, _GRAPHS)} }}"
        )
        assert _edges(sparql) & _CROSS_MODULE == set()

    def test_a_domain_anchor_still_narrows_and_the_traversal_form_has_no_gates(self) -> None:
        anchored = object_properties_sparql(_PREFIX, limit=100, graph_iris=_GRAPHS, domain_iris=[str(EX.Housemate)])
        assert _edges(anchored) == {"hasResident", "hasDevice", "hasGenreInterest", "hasNetworkAffinity"}
        assert _edges(object_properties_sparql(_PREFIX, limit=100, graph_iris=_GRAPHS)) == _ALL_EDGES


def _builder() -> TBoxContextBuilder:
    return TBoxContextBuilder(_Client(_dataset()), _TEMPLATE)


class TestTBox:
    async def _build(self, hits: list[VectorHit], query: str = "") -> Any:
        return await _builder().build(hits, _NS, query=query, backend=StructuredBackend.RDF_SPARQL)

    async def test_the_full_namespace_context_has_every_link_parent_and_property(self) -> None:
        tbox = await self._build([])
        assert {op["uri"].rsplit("#")[-1] for op in tbox.object_properties} >= _CROSS_MODULE
        parents = {c["uri"].rsplit("#")[-1]: (c.get("parent") or "").rsplit("#")[-1] for c in tbox.classes}
        assert parents["Genre"] == "Concept" and parents["GenreInterest"] == "Affinity"
        props = {(p["uri"].rsplit("#")[-1], p["domain"].rsplit("#")[-1]) for p in tbox.properties}
        assert ("affinityCount", "Housemate") in props and ("genreLabel", "Genre") in props

    async def test_the_vector_hit_context_reads_across_modules(self) -> None:
        hits = [
            VectorHit(type="ontology_class", score=0.9, entity_id="Genre", uri=str(EX.Genre)),
            VectorHit(type="ontology_property", score=0.8, entity_id="affinityCount", uri=str(EX.affinityCount)),
        ]
        classes, props = await _builder()._fetch_ontology_context(hits, _NS, _GRAPHS, StructuredBackend.RDF_SPARQL)
        by_uri = {c["uri"]: c for c in classes}
        assert by_uri[str(EX.Genre)].get("parent") == str(EX.Concept)
        assert str(EX.Housemate) in by_uri  # the domain class of a property published in another module
        assert {p["uri"] for p in props} >= {str(EX.affinityCount), str(EX.genreLabel)}

    async def test_the_label_match_context_reads_parents_across_modules(self) -> None:
        classes, _ = await _builder()._fetch_by_entities("which genre", _NS, _GRAPHS, StructuredBackend.RDF_SPARQL)
        assert {c["uri"]: c.get("parent") for c in classes}[str(EX.Genre)] == str(EX.Concept)

    async def test_the_declared_property_is_named_for_a_variable_predicate(self) -> None:
        tbox = await self._build([])
        sparql = (
            f"PREFIX ex: <{EX}> SELECT ?h WHERE {{ ?h a ex:Housemate ; ex:hasGenreInterest ?aff . "
            "?aff ?p ?genre . ?genre a ex:Genre }"
        )
        (finding,) = check(sparql, tbox.object_properties, tbox.hierarchy)
        assert finding.rule == "variable_predicate" and f"<{EX.aboutGenre}>" in finding.message


class TestValidator:
    async def test_terms_of_every_module_are_found(self) -> None:
        validator = SPARQLValidator(_Client(_dataset()), _TEMPLATE)
        sparql = (
            f"PREFIX ex: <{EX}> SELECT ?g WHERE {{ ?h a ex:Housemate ; ex:hasGenreInterest ?a . ?a ex:aboutGenre ?g }}"
        )
        assert (await validator._validate_uris(sparql, _NS, graph_iris=_GRAPHS)).valid


class TestModuleBoundaries:
    def test_an_end_class_label_in_a_translation_module_still_counts(self) -> None:
        ds = _dataset()
        taxonomy = ds.graph(URIRef(f"{_PREFIX}taxonomy"))
        taxonomy.remove((EX.Network, RDFS.label, None))
        labels = ds.graph(URIRef(f"{_PREFIX}labels"))
        labels.add((URIRef("http://example.org/labels"), RDF.type, OWL.Ontology))
        labels.add((EX.Network, RDFS.label, Literal("Network", lang="en")))
        assert "forNetwork" in _edges(_gated([*_GRAPHS, f"{_PREFIX}labels"]), ds)

    def test_the_fallback_puts_each_part_side_by_side_with_its_filter_at_the_top(self) -> None:
        where = _gated(None).split("WHERE {", 1)[1]
        # property, then label and gates of each end: five parts, five graph variables, five top-level filters
        assert [f"GRAPH ?{v} {{" in where for v in ("g", "g1", "g2", "g3", "g4")] == [True] * 5
        assert where.count("STRSTARTS") == 5 and "{\n          GRAPH ?g" not in where


class TestSuperclassDomains:
    @pytest.mark.parametrize(
        ("extra", "prop", "cap", "verdicts"),
        [
            pytest.param(_CONCEPT, EX.conceptCode, None, [True, False], id="superclass_in_another_module"),
            pytest.param(_ROOT, EX.rootCode, None, [True, False], id="two_modules_up"),
            # Genre and Housemate expanded, Concept is not: a closure cut short is unknown, not a mismatch.
            pytest.param(_ROOT, EX.rootCode, 2, [None, False], id="closure_cut_short"),
        ],
    )
    async def test_domain_verdicts(self, monkeypatch: pytest.MonkeyPatch, extra, prop, cap, verdicts) -> None:
        if cap is not None:
            monkeypatch.setattr(native_validator, "_MAX_SUPERCLASSES", cap)
        ds = _dataset()
        for triple in extra:
            ds.graph(URIRef(f"{_PREFIX}core")).add(triple)
        validator = SPARQLValidator(_Client(ds), _TEMPLATE)
        pairs = [(str(EX.Genre), str(prop)), (str(EX.Housemate), str(prop))]
        assert list((await validator._domain_verdicts(pairs, _NS, _GRAPHS)).values()) == verdicts
