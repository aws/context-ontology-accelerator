# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A published version declares exactly one ``owl:Ontology`` (OWL 2 Mapping to RDF, 3.1.2).

The induce API normalizes ``ontology_uri_prefix`` to end in ``#`` or ``/`` and
stores that value as the ontology_id, which is what publish passes to
``stamp_version``.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from coa_ontology.inducer.services.data_catalog import CatalogColumn, CatalogConstraint, CatalogTable
from coa_ontology.inducer.strategies.table_to_ontology import TableToOntologyStrategy
from coa_ontology.inducer.unstructured.services.serializer import serialize
from coa_ontology.versions import snapshot
from rdflib import OWL, RDF, RDFS, Graph, Literal, URIRef

pytestmark = pytest.mark.unit

PREFIXES = ("https://example.com/ontology/sales#", "https://example.com/ontology/sales/")


def _orders() -> list[CatalogTable]:
    return [
        CatalogTable(
            id="a:orders",
            name="orders",
            fullyQualifiedName="public.orders",
            datasourceId="ds-a",
            sourceSchema="public",
            columns=[CatalogColumn(name="order_id", dataType="INT", constraint="PRIMARY_KEY")],
            tableConstraints=[CatalogConstraint(constraintType="PRIMARY_KEY", columns=["order_id"])],
        )
    ]


def _headers(g: Graph) -> set[URIRef]:
    return set(g.subjects(RDF.type, OWL.Ontology))


@pytest.mark.parametrize("prefix", PREFIXES)
def test_table_induction_then_publish_stamp_declares_one_ontology(prefix):
    g, _ = TableToOntologyStrategy()._build_proposal_ontology(prefix, _orders(), [])
    snapshot.stamp_version(g, prefix, 1)

    headers = _headers(g)
    assert len(headers) == 1, sorted(map(str, headers))
    (header,) = headers
    assert list(g.objects(header, RDFS.label))
    assert list(g.objects(header, OWL.versionInfo))


@pytest.mark.parametrize("prefix", PREFIXES)
def test_document_induction_then_publish_stamp_declares_one_ontology(prefix):
    _, g = serialize(Graph(), "unstructured", prefix, datetime(2026, 12, 17, tzinfo=UTC))
    snapshot.stamp_version(g, prefix, 1)

    headers = _headers(g)
    assert len(headers) == 1, sorted(map(str, headers))


def _two_headers(prefix: str) -> Graph:
    g = Graph()
    stale, kept = URIRef(prefix[:-1]), URIRef(prefix)
    g.add((stale, RDF.type, OWL.Ontology))
    g.add((stale, RDFS.label, Literal("unstructured")))
    g.add((stale, RDFS.label, Literal("提案オントロジー", lang="ja")))
    g.add((kept, RDF.type, OWL.Ontology))
    g.add((kept, OWL.versionInfo, Literal("v1")))
    return g


@pytest.mark.parametrize("prefix", PREFIXES)
def test_both_labels_stay_on_the_one_header(prefix):
    g = _two_headers(prefix)
    snapshot.stamp_version(g, prefix, 2)

    assert _headers(g) == {URIRef(prefix)}
    assert {str(label) for label in g.objects(URIRef(prefix), RDFS.label)} == {"unstructured", "提案オントロジー"}
    assert [str(v) for v in g.objects(URIRef(prefix), OWL.versionInfo)] == ["v2"]


@pytest.mark.parametrize("prefix", PREFIXES)
def test_an_unedited_draft_stamps_to_the_file_a_plain_accept_publishes(prefix):
    accepted = _two_headers(prefix)
    snapshot.stamp_version(accepted, prefix, 2)
    draft = snapshot.clean_incoming(accepted.serialize(format="turtle"))
    snapshot.stamp_version(draft, prefix, 2)

    assert _headers(draft) == {URIRef(prefix)}
    assert len(list(draft.objects(URIRef(prefix), RDFS.label))) == 2
    assert snapshot.canonical_nt(draft) == snapshot.canonical_nt(accepted)


def test_an_ontology_id_without_a_last_hash_or_slash_is_stamped_in_place():
    onto = "https://example.com/onto"
    g = Graph()
    g.add((URIRef(onto), RDF.type, OWL.Ontology))
    g.add((URIRef("https://example.com/ont"), RDF.type, OWL.Ontology))
    snapshot.stamp_version(g, onto, 1)

    assert _headers(g) == {URIRef(onto), URIRef("https://example.com/ont")}


def test_a_node_that_is_not_an_ontology_header_is_left_alone():
    prefix = "https://example.com/ontology/sales/"
    g = Graph()
    g.add((URIRef(prefix[:-1]), RDF.type, OWL.Class))
    snapshot.stamp_version(g, prefix, 1)

    assert (URIRef(prefix[:-1]), RDF.type, OWL.Class) in g


@pytest.mark.parametrize("prefix", PREFIXES)
def test_the_first_publish_after_the_fix_shows_no_schema_change(prefix):
    before, _ = TableToOntologyStrategy()._build_proposal_ontology(prefix, _orders(), [])
    # The old stamp: a second header on the ontology_id.
    before.add((URIRef(prefix), RDF.type, OWL.Ontology))
    before.add((URIRef(prefix), OWL.versionInfo, Literal("v1")))
    after, _ = TableToOntologyStrategy()._build_proposal_ontology(prefix, _orders(), [])
    snapshot.stamp_version(after, prefix, 1)

    assert len(_headers(before)) == 2
    assert len(_headers(after)) == 1
    diff = snapshot.compute_diff(before, after)
    assert diff["classes"] == {"added": [], "removed": [], "changed": []}
    assert not any(entry[change] for entry in diff.values() for change in entry)
