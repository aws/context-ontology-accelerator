# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A namespace published as several modules: every term's triples live in its own module's named graph.

The shape of a real graph ontology: ``core`` (housemates, people, devices), ``taxonomy`` (genres, networks under a
concept class) and ``derived`` (affinities linking the two). Object properties in ``derived`` join classes of
``core`` and ``taxonomy``, a ``derived`` datatype property describes a ``core`` class, and a ``taxonomy`` class has
its superclass in ``core``. The importer writes each class's ``isMapped`` / ``queryBackend`` markers and its label
into the class's own graph. A query that puts a whole body in one ``GRAPH`` block finds none of these links.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.query_utils import graph_scoped_body, namespace_graph_prefix, object_properties_sparql
from coa_serve.tier2.ontop.sparql_validator import SPARQLValidator
from coa_serve.tier2.ontop.tbox_context import _IS_MAPPED_IRI, TBoxContextBuilder
from coa_serve.tier2.ontop.types import VectorHit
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
        "objects": [("hasIndividual", "Housemate", "Individual"), ("hasDevice", "Housemate", "Device")],
        "data": [("housemateSize", "Housemate")],
    },
    "taxonomy": {
        "classes": [("Genre", "Concept"), ("Network", "Concept")],
        "objects": [],
        "data": [("genreLabel", "Genre"), ("networkLabel", "Network")],
    },
    "derived": {
        "classes": [("Affinity", ""), ("GenreAffinity", "Affinity"), ("NetworkAffinity", "Affinity")],
        "objects": [
            ("hasGenreAffinity", "Housemate", "GenreAffinity"),
            ("forGenre", "GenreAffinity", "Genre"),
            ("hasNetworkAffinity", "Housemate", "NetworkAffinity"),
            ("forNetwork", "NetworkAffinity", "Network"),
        ],
        "data": [("affinityScore", "Affinity"), ("affinityCount", "Housemate")],
    },
}
_CROSS_MODULE = {"hasGenreAffinity", "forGenre", "hasNetworkAffinity", "forNetwork"}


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
    """A graph client answering from the dataset, as the serve-layer client shapes rows."""

    def __init__(self, ds: Dataset) -> None:
        self.ds = ds

    async def query(self, sparql: str) -> list[dict[str, Any]]:
        return [{k: str(v) for k, v in row.asdict().items()} for row in self.ds.query(sparql)]

    async def ask(self, sparql: str) -> bool:
        return bool(self.ds.query(sparql).askAnswer)


def _edges(sparql: str) -> set[str]:
    return {str(r["op"]).rsplit("#", 1)[-1] for r in _dataset().query(sparql)}


_ALL_EDGES = {name for terms in _MODULES.values() for name, *_ in terms["objects"]}


class TestJoinPaths:
    def test_one_graph_block_around_the_whole_body_loses_them(self) -> None:
        # The former query shape, kept here as the measured regression.
        body = """?op a owl:ObjectProperty . ?op rdfs:domain ?domain . ?op rdfs:range ?range .
            ?domain rdfs:label ?domainLabel . ?range rdfs:label ?rangeLabel ."""
        sparql = (
            "PREFIX owl: <http://www.w3.org/2002/07/owl#> PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
            f"SELECT ?op WHERE {{ {graph_scoped_body(body, _PREFIX, _GRAPHS)} }}"
        )
        assert _edges(sparql) & _CROSS_MODULE == set()

    def test_the_sql_gate_still_excludes_graph_classes_across_modules(self) -> None:
        sparql = object_properties_sparql(
            _PREFIX, limit=100, mapped_gate_iri=_IS_MAPPED_IRI, graph_iris=_GRAPHS, query_backend=StructuredBackend.SQL
        )
        assert _edges(sparql) == set()


class TestTBox:
    async def _build(self, hits: list[VectorHit], query: str = "") -> Any:
        builder = TBoxContextBuilder(_Client(_dataset()), _TEMPLATE)
        return await builder.build(hits, _NS, query=query, backend=StructuredBackend.RDF_SPARQL)


class TestValidator:
    async def test_a_domain_on_a_superclass_in_another_module_is_compatible(self) -> None:
        ds = _dataset()
        ds.graph(URIRef(f"{_PREFIX}core")).add((EX.conceptCode, RDFS.domain, EX.Concept))
        validator = SPARQLValidator(_Client(ds), _TEMPLATE)
        pairs = [(str(EX.Genre), str(EX.conceptCode)), (str(EX.Housemate), str(EX.conceptCode))]
        assert list((await validator._domain_verdicts(pairs, _NS, _GRAPHS)).values()) == [True, False]

    async def test_terms_of_every_module_are_found(self) -> None:
        validator = SPARQLValidator(_Client(_dataset()), _TEMPLATE)
        sparql = (
            f"PREFIX ex: <{EX}> SELECT ?g WHERE {{ ?h a ex:Housemate ; ex:hasGenreAffinity ?a . ?a ex:forGenre ?g }}"
        )
        assert (await validator._validate_uris(sparql, _NS, graph_iris=_GRAPHS)).valid


class TestModuleBoundaries:
    @staticmethod
    def _sql_dataset() -> Dataset:
        """SQL classes in core; Crosswalk's graph marker is written into another module's graph."""
        ds = _dataset()
        core, derived = ds.graph(URIRef(f"{_PREFIX}core")), ds.graph(URIRef(f"{_PREFIX}derived"))
        for name, parent in (("Ticket", ""), ("Crosswalk", ""), ("SubTicket", "Crosswalk")):
            core.add((EX[name], RDF.type, OWL.Class))
            core.add((EX[name], RDFS.label, Literal(name)))
            core.add((EX[name], URIRef(_IS_MAPPED_IRI), Literal(True)))
            if parent:
                core.add((EX[name], RDFS.subClassOf, EX[parent]))
        derived.add((EX.Crosswalk, _BACKEND, Literal(StructuredBackend.RDF_SPARQL.value)))
        for name, rng in (("ticketOf", "Crosswalk"), ("subTicketOf", "Ticket")):
            core.add((EX[name], RDF.type, OWL.ObjectProperty))
            core.add((EX[name], RDFS.domain, EX.SubTicket if name == "subTicketOf" else EX.Ticket))
            core.add((EX[name], RDFS.range, EX[rng]))
        return ds


class TestSuperclassClosure:
    def _ds(self) -> Dataset:
        ds = _dataset()
        core = ds.graph(URIRef(f"{_PREFIX}core"))
        core.add((EX.Concept, RDFS.subClassOf, EX.Root))
        core.add((EX.rootCode, RDFS.domain, EX.Root))
        return ds

    async def test_a_domain_two_modules_up_is_compatible(self) -> None:
        validator = SPARQLValidator(_Client(self._ds()), _TEMPLATE)
        pairs = [(str(EX.Genre), str(EX.rootCode)), (str(EX.Housemate), str(EX.rootCode))]
        assert list((await validator._domain_verdicts(pairs, _NS, _GRAPHS)).values()) == [True, False]

    async def test_a_closure_cut_short_is_unknown_not_a_mismatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_serve.tier2.ontop import sparql_validator as module

        monkeypatch.setattr(module, "_MAX_SUPERCLASSES", 2)  # Genre and Housemate expanded; Concept is not
        validator = SPARQLValidator(_Client(self._ds()), _TEMPLATE)
        pairs = [(str(EX.Genre), str(EX.rootCode)), (str(EX.Housemate), str(EX.rootCode))]
        assert list((await validator._domain_verdicts(pairs, _NS, _GRAPHS)).values()) == [None, False]
