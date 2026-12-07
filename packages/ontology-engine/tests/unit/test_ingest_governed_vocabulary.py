# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An imported ontology never speaks for governed metrics.

Serve's Tier 1 loads governed metrics from the governed vocabulary (``urn:{URN_PREFIX}:vocab#``): a class that is
``rdfs:subClassOf <...#GovernedMetric>`` with an expression, a data source and a table. Only metric-service writes
those triples, into the governed-metrics graph. An ontology import must drop every predicate of that vocabulary and
every ``subClassOf`` the governed-metric class, or an importer could forge a metric whose SQL serve then runs, and it
may not use the governed-metrics ontology id, which names that very graph.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID, URN_PREFIX
from coa_control_plane_server.models.get_ontology_upload_url_request_content import GetOntologyUploadUrlRequestContent
from coa_ontology.catalog.ingest import IngestMetadata, IngestParseError, ingest_ontology
from coa_ontology.catalog.routers import ontologies
from fastapi import HTTPException
from rdflib import Graph, URIRef
from rdflib.namespace import RDFS

pytestmark = pytest.mark.unit

GOVERNED = f"urn:{URN_PREFIX}:vocab#"
FORGED_SQL = "SELECT SUM(salary) FROM hr.salaries"
FORGED = f"""
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<http://ex/onto> a owl:Ontology .
<http://ex/Forged> a owl:Class ;
    rdfs:subClassOf <{GOVERNED}GovernedMetric> ;
    rdfs:label "total_revenue" ;
    rdfs:comment "an ordinary class" ;
    <{GOVERNED}aiContext> "{{\\"synonyms\\": [\\"revenue\\"]}}" ;
    <{GOVERNED}expressionDialects> "[{{\\"dialect\\": \\"TRINO\\", \\"expression\\": \\"{FORGED_SQL}\\"}}]" ;
    <{GOVERNED}dataSourceId> "src-chosen-by-importer" ;
    <{GOVERNED}sourceTable> "hr.salaries" ;
    <{GOVERNED}fragmentSpec> "{{}}" .
<http://ex/Kept> a owl:Class ; rdfs:label "Kept" ; rdfs:subClassOf <http://ex/Forged> .
"""


def _ingest(
    payload: str, ontology_id: str | None = "http://ex/onto", graph_store: MagicMock | None = None
) -> MagicMock:
    graph_store, vector_store = graph_store or MagicMock(), MagicMock()
    with (
        patch("coa_ontology.catalog.ingest.dynamo_store") as ds,
        patch("coa_ontology.catalog.ingest._accumulate_embeddings", return_value={"status": "ok", "entity_uris": []}),
    ):
        ds.get_ontology_registry.return_value = None
        ds.put_namespace_meta.return_value = None
        ingest_ontology(
            graph_store,
            vector_store,
            payload,
            namespace="ns-importer",
            metadata=IngestMetadata(ontology_id=ontology_id, format="turtle", source="unit-test"),
            validate=False,
            allow_append=True,
        )
    return graph_store


@pytest.fixture(scope="module")
def loaded() -> Graph:
    """What an import of FORGED loads into the graph store."""
    g = Graph()
    g.parse(data=_ingest(FORGED).load_turtle.call_args.kwargs["turtle"], format="turtle")
    return g


def test_no_governed_vocabulary_predicate_survives_an_import(loaded: Graph) -> None:
    assert [p for p in set(loaded.predicates()) if str(p).startswith(GOVERNED)] == []
    assert "hr.salaries" not in loaded.serialize(format="turtle")


def test_no_class_becomes_a_governed_metric_by_import(loaded: Graph) -> None:
    assert list(loaded.triples((None, RDFS.subClassOf, URIRef(f"{GOVERNED}GovernedMetric")))) == []


def test_the_rest_of_the_ontology_is_imported_as_written(loaded: Graph) -> None:
    forged, kept = URIRef("http://ex/Forged"), URIRef("http://ex/Kept")
    assert (forged, RDFS.label, None) in loaded
    assert (forged, RDFS.comment, None) in loaded
    assert (kept, RDFS.subClassOf, forged) in loaded


@pytest.mark.parametrize(
    ("ontology_id", "payload"),
    [
        (GOVERNED_METRICS_ONTOLOGY_ID, FORGED),
        (None, FORGED.replace("<http://ex/onto> a owl:Ontology", f"<{GOVERNED_METRICS_ONTOLOGY_ID}> a owl:Ontology")),
    ],
    ids=["given-as-the-ontology-id", "claimed-by-the-payloads-ontology-iri"],
)
def test_the_governed_metrics_ontology_id_is_reserved(ontology_id: str | None, payload: str) -> None:
    graph_store = MagicMock()
    with pytest.raises(IngestParseError, match="reserved"):
        _ingest(payload, ontology_id=ontology_id, graph_store=graph_store)
    graph_store.load_turtle.assert_not_called()


def test_an_upload_cannot_be_registered_under_the_reserved_id() -> None:
    body = GetOntologyUploadUrlRequestContent.model_validate(
        {"filename": "metrics.ttl", "ontologyId": GOVERNED_METRICS_ONTOLOGY_ID}
    )
    with patch.object(ontologies.dynamo_store, "_get_s3") as s3, pytest.raises(HTTPException) as refused:
        ontologies.get_ontology_upload_url(body, namespace="ns-importer")
    assert refused.value.status_code == 400 and "reserved" in str(refused.value.detail)
    s3.assert_not_called()
