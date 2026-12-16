# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The class listings return named classes only, never anonymous class expressions.

Runs the store's real SPARQL for graph search, the ontology overview and the namespace
schema against an in-memory dataset that holds blank-node classes next to named ones.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from coa_ontology.stores import neptune_db_graph as ndb
from coa_ontology.stores.neptune_db_graph import NeptuneDBGraphStore
from rdflib import OWL, RDF, RDFS, BNode, Dataset, Literal, URIRef

NS = "test-ns"
ONTOLOGY_ID = "onto"
CLAIM = "http://example.org/insurance#Claim"
POLICY = "http://example.org/insurance#Policy"
COVERAGE = "urn:example:Coverage"
NAMED = {CLAIM, POLICY, COVERAGE}


def _dataset() -> Dataset:
    """Three named classes (one with a ``urn:`` IRI) and four anonymous ones, one of them labelled."""
    ds = Dataset()
    g = ds.graph(URIRef(ndb._ontology_graph_uri(ONTOLOGY_ID, NS)))
    g.add((URIRef(CLAIM), RDF.type, OWL.Class))
    g.add((URIRef(CLAIM), RDFS.label, Literal("Claim")))
    g.add((URIRef(POLICY), RDF.type, OWL.Class))
    g.add((URIRef(POLICY), RDFS.subClassOf, URIRef(CLAIM)))
    g.add((URIRef(COVERAGE), RDF.type, OWL.Class))
    for i in range(3):
        anonymous = BNode(f"a{i}")
        g.add((anonymous, RDF.type, OWL.Class))
        g.add((anonymous, OWL.unionOf, RDF.nil))
    # A labelled one.
    labelled = BNode("a3")
    g.add((labelled, RDF.type, OWL.Class))
    g.add((labelled, RDFS.label, Literal("Claim expression")))
    return ds


@pytest.fixture
def store():
    dataset = _dataset()

    def run(sparql: str) -> dict:
        return json.loads(dataset.query(sparql).serialize(format="json"))

    with patch.object(ndb, "_sparql_query", side_effect=run):
        yield NeptuneDBGraphStore(endpoint="https://fake:8182", namespace=NS)


@pytest.mark.unit
class TestBlankNodeClasses:
    @pytest.mark.parametrize("kind", ["class", None])
    def test_search_and_count_return_named_classes_only(self, store, kind):
        hits = store.search_entities(query="*", namespace=NS, kind=kind, limit=100)
        total = store.count_entities(query="*", namespace=NS, kind=kind)
        assert {h["uri"] for h in hits} == NAMED
        assert total == len(NAMED)

    def test_text_search_does_not_match_a_labelled_anonymous_class(self, store):
        hits = store.search_entities(query="claim", namespace=NS, kind="class", limit=100)
        total = store.count_entities(query="claim", namespace=NS, kind="class")
        assert {h["uri"] for h in hits} == {CLAIM}
        assert total == 1

    def test_overview_lists_named_classes_only(self, store):
        overview = store.get_ontology_overview(ONTOLOGY_ID)
        assert {c["uri"] for c in overview["classes"]} == NAMED

    def test_sample_overview_lists_named_classes_only(self, store):
        overview = store.get_ontology_overview(ONTOLOGY_ID, sample=True)
        assert {c["uri"] for c in overview["classes"]} == NAMED

    def test_class_count_excludes_anonymous_classes(self, store):
        assert store.count_classes_and_properties(ONTOLOGY_ID) == {"classes": len(NAMED), "properties": 0}

    def test_schema_lists_named_classes_only(self, store):
        schema = store.get_namespace_schema(NS, include_properties=False)
        assert {c["uri"] for c in schema["classes"]} == NAMED

    def test_schema_max_results_counts_named_classes(self, store):
        """The page limit applies to named classes: the four anonymous ones must not fill it."""
        schema = store.get_namespace_schema(NS, include_properties=False, max_results=3)
        assert {c["uri"] for c in schema["classes"]} == NAMED
