# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A caller whose grant declares allowedMetrics reads no governed metric through the ontology graph.

Containment: for such a caller the proxy marks the request, and every namespace-wide read leaves out
the namespace's governed-metrics graph and the governed metrics' embeddings, permitted metrics included. A governed
metric then answers exactly like a missing class, the governedMetricFor edges on measured classes are gone, and
counts are exact because the whole graph is left out. Without the mark every answer is byte-identical to today's
(the golden was recorded before the change).

The store's own SPARQL runs over a local rdflib dataset, and the vector store's filters over a local AOSS stand-in.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID, URN_PREFIX, governed_envelope_graph
from coa_ontology.main import app
from coa_ontology.stores import neptune_db_graph as ndb
from coa_ontology.stores.neptune_db_graph import NeptuneDBGraphStore
from coa_ontology.stores.opensearch_vector import OpenSearchVectorStore
from fastapi.testclient import TestClient
from rdflib import Dataset, Literal, URIRef
from rdflib.namespace import OWL, RDF, RDFS

pytestmark = pytest.mark.unit

NS = "3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e"
HIDDEN = {"X-Coa-Governed-Metrics": "hidden"}
SHOP = "https://example.org/shop#"
VOCAB = f"urn:{URN_PREFIX}:vocab#"
METRIC = f"urn:{URN_PREFIX}:{NS}:metric:revenue"
MISSING = f"urn:{URN_PREFIX}:{NS}:metric:never_defined"
GOLDEN = Path(__file__).resolve().parents[1] / "fixtures" / "governed_containment_unrestricted.json"

REQUESTS: dict[str, tuple[str, str, dict[str, Any] | None]] = {
    "search": ("GET", f"/graph/search?q=revenue&namespace={NS}", None),
    "search-excluding-another": (
        "GET",
        f"/graph/search?q=revenue&namespace={NS}&exclude_ontology_id=https%3A%2F%2Fexample.org%2Fother%23",
        None,
    ),
    "class-metric": ("GET", f"/graph/class/?uri={METRIC}&namespace={NS}", None),
    "class-missing": ("GET", f"/graph/class/?uri={MISSING}&namespace={NS}", None),
    "vertex-metric": ("GET", f"/graph/vertex?uri={METRIC}&namespace={NS}", None),
    "vertex-missing": ("GET", f"/graph/vertex?uri={MISSING}&namespace={NS}", None),
    "object-property-governed": (
        "GET",
        f"/graph/object-property/?uri={VOCAB}governedMetricFor&namespace={NS}".replace("#", "%23"),
        None,
    ),
    "object-property-missing": ("GET", f"/graph/object-property/?uri={SHOP}never%23x&namespace={NS}", None),
    "class-measured": ("GET", f"/graph/class/?uri={SHOP}Customer&namespace={NS}".replace("#", "%23"), None),
    "schema": ("GET", f"/graph/schema?namespace={NS}", None),
    "embeddings-by-entity-metric": ("GET", f"/embeddings/by-entity/{METRIC}?namespace={NS}", None),
    "embeddings-search-metric": (
        "POST",
        f"/embeddings/search?namespace={NS}",
        {"vector": [1.0, 0.0], "embedding_type": "lexical", "model_id": "m", "entity_type": "metric"},
    ),
    "embeddings-search-class": (
        "POST",
        f"/embeddings/search?namespace={NS}",
        {"vector": [1.0, 0.0], "embedding_type": "lexical", "model_id": "m"},
    ),
}
# Requests whose unmarked answer is byte-identical to another's: the golden stores that answer once, under the other.
SAME_ANSWER = {
    "search-excluding-another": "search",
    "vertex-missing": "class-missing",
    "object-property-missing": "class-missing",
    "embeddings-search-metric": "embeddings-by-entity-metric",
}


def _dataset() -> Dataset:
    data = Dataset()
    shop = data.graph(URIRef(ndb._ontology_graph_uri(SHOP, NS)))
    for name in ("Customer", "Order"):
        shop.add((URIRef(SHOP + name), RDF.type, OWL.Class))
        shop.add((URIRef(SHOP + name), RDFS.label, Literal(name)))
    band = URIRef(SHOP + "revenue_band")
    shop.add((band, RDF.type, OWL.DatatypeProperty))
    shop.add((band, RDFS.label, Literal("revenue band")))
    shop.add((band, RDFS.domain, URIRef(SHOP + "Customer")))

    governed = data.graph(URIRef(ndb._ontology_graph_uri(GOVERNED_METRICS_ONTOLOGY_ID, NS)))
    base, metric, edge = URIRef(VOCAB + "GovernedMetric"), URIRef(METRIC), URIRef(VOCAB + "governedMetricFor")
    governed.add((base, RDF.type, OWL.Class))
    governed.add((base, RDFS.label, Literal("Governed Metric")))
    governed.add((edge, RDF.type, OWL.ObjectProperty))
    governed.add((edge, RDFS.label, Literal("governed metric for")))
    governed.add((metric, RDF.type, OWL.Class))
    governed.add((metric, RDFS.subClassOf, base))
    governed.add((metric, RDFS.label, Literal("revenue")))
    governed.add((metric, RDFS.comment, Literal("Total revenue")))
    governed.add((metric, edge, URIRef(SHOP + "Customer")))
    return data


class _Aoss:
    """The AOSS calls the vector store makes, applying their filters to two stored embeddings."""

    DOCS = (
        {"entity_uri": METRIC, "ontology_id": GOVERNED_METRICS_ONTOLOGY_ID, "entity_type": "metric"},
        {"entity_uri": SHOP + "Customer", "ontology_id": SHOP, "entity_type": "class"},
    )

    def _docs(self, filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        common = {"embedding_type": "lexical", "model_id": "m", "namespace": NS, "embedding": [1.0, 0.0]}
        return [{**common, **d} for d in self.DOCS if all(_holds({**common, **d}, f) for f in filters)]

    def filter_search(self, index: str, filters: list[dict[str, Any]], size: int = 10, **_: Any) -> list[dict]:
        return self._docs(filters)[:size]

    def knn_search(self, index: str, vector: list[float], top_k: int = 10, filters: Any = None, **_: Any) -> list:
        return [{**d, "_score": 1.0} for d in self._docs(filters or [])][:top_k]


def _holds(doc: dict[str, Any], clause: dict[str, Any]) -> bool:
    if "terms" in clause:
        ((field, values),) = clause["terms"].items()
        return doc.get(field) in values
    if "term" in clause:
        ((field, value),) = clause["term"].items()
        return doc.get(field) == value
    if "bool" in clause:
        inner = clause["bool"]
        return all(_holds(doc, c) for c in inner.get("filter", [])) and not any(
            _holds(doc, c) for c in inner.get("must_not", [])
        )
    raise AssertionError(f"unexpected clause {clause}")


@pytest.fixture()
def data() -> Dataset:
    return _dataset()


@pytest.fixture()
def client(data: Dataset) -> Any:
    vectors = OpenSearchVectorStore(namespace=NS)
    vectors._client = _Aoss()
    with (
        patch.object(ndb, "_sparql_query", lambda text: json.loads(data.query(text).serialize(format="json"))),
        patch("coa_ontology.catalog.routers.graph._graph", return_value=NeptuneDBGraphStore(namespace=NS)),
        patch("coa_ontology.catalog.routers.embeddings._vec", return_value=vectors),
    ):
        yield TestClient(app)


def _answer(client: TestClient, name: str, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    method, url, body = REQUESTS[name]
    response = client.request(method, url, json=body, headers=headers or {})
    return response.status_code, response.json()


_UNORDERED = ("graph_uris", "edges", "types")  # built from sets in get_vertex: their order differs between processes


def _ordered(value: Any) -> Any:
    """``value`` with the lists the service builds from sets sorted, so two equal answers compare equal."""
    if isinstance(value, dict):
        return {
            k: sorted((_ordered(v) for v in item), key=lambda v: json.dumps(v, sort_keys=True))
            if k in _UNORDERED
            else _ordered(item)
            for k, item in value.items()
        }
    if isinstance(value, list):
        return [_ordered(v) for v in value]
    return value


class TestRestrictedCaller:
    def test_search_leaves_out_the_governed_graph_and_counts_exactly(self, client: TestClient) -> None:
        status, body = _answer(client, "search", HIDDEN)
        assert status == 200
        assert [h["uri"] for h in body["hits"]] == [SHOP + "revenue_band"]
        assert body["total_count"] == 1

    def test_search_excluding_another_ontology_still_leaves_out_the_governed_graph(self, client: TestClient) -> None:
        status, body = _answer(client, "search-excluding-another", HIDDEN)
        assert status == 200
        assert METRIC not in json.dumps(body) and body["total_count"] == 1

    @pytest.mark.parametrize(
        ("governed", "missing"),
        [
            ("class-metric", "class-missing"),
            ("vertex-metric", "vertex-missing"),
            ("object-property-governed", "object-property-missing"),
        ],
    )
    def test_a_governed_vertex_answers_exactly_like_a_missing_one(
        self, client: TestClient, governed: str, missing: str
    ) -> None:
        answer = _answer(client, governed, HIDDEN)
        assert answer[0] == 404
        assert _ordered(answer) == _ordered(_answer(client, missing, HIDDEN))

    def test_a_measured_class_loses_its_governed_metric_for_edges(self, client: TestClient) -> None:
        status, body = _answer(client, "class-measured", HIDDEN)
        assert status == 200
        assert METRIC not in json.dumps(body) and "governedMetricFor" not in json.dumps(body)
        assert body["graph_uris"] == [ndb._ontology_graph_uri(SHOP, NS)]

    def test_the_schema_lists_no_governed_class(self, client: TestClient) -> None:
        status, body = _answer(client, "schema", HIDDEN)
        assert status == 200
        assert sorted(c["uri"] for c in body["classes"]) == [SHOP + "Customer", SHOP + "Order"]

    @pytest.mark.parametrize("name", ["embeddings-by-entity-metric", "embeddings-search-metric"])
    def test_no_governed_metric_embedding_is_answered(self, client: TestClient, name: str) -> None:
        assert _answer(client, name, HIDDEN) == (200, [])

    def test_other_embeddings_are_still_answered(self, client: TestClient) -> None:
        status, body = _answer(client, "embeddings-search-class", HIDDEN)
        assert status == 200 and [h["entity_uri"] for h in body] == [SHOP + "Customer"]


@pytest.mark.parametrize("storage", ["raw", "envelope"])
def test_deleted_embeddings_are_absent_and_do_not_take_the_only_search_slot(client, data, monkeypatch, storage):
    if storage == "envelope":
        raw = data.graph(URIRef(ndb._ontology_graph_uri(GOVERNED_METRICS_ONTOLOGY_ID, NS)))
        raw.remove((URIRef(METRIC), None, None))
        envelopes = data.graph(URIRef(governed_envelope_graph(NS)))
        subject = URIRef("urn:coa:example:governed:metric:key")
        for predicate, value in [("governedName", "revenue"), ("governedKind", "metric"), ("governedEnvelope", "{}")]:
            envelopes.add((subject, URIRef(VOCAB + predicate), Literal(value)))
    # A copied RDF definition in an imported graph cannot keep a removed metric live.
    imported = data.graph(URIRef(ndb._ontology_graph_uri(SHOP, NS)))
    imported.add((URIRef(MISSING), RDF.type, OWL.Class))
    imported.add((URIRef(MISSING), RDFS.subClassOf, URIRef(VOCAB + "GovernedMetric")))
    imported.add((URIRef(MISSING), RDFS.label, Literal("never_defined")))
    metric, ontology = _Aoss.DOCS
    # The index still has the old vector after deletion. An unrelated ontology uses the same URI.
    ordinary = {**ontology, "entity_uri": MISSING}
    monkeypatch.setattr(_Aoss, "DOCS", ({**metric, "entity_uri": MISSING}, metric, ordinary))
    response = client.get(f"/embeddings/by-entity/{MISSING}", params={"namespace": NS})
    assert response.status_code == 200
    assert [row["entity_type"] for row in response.json()] == ["class"]
    _, url, query = REQUESTS["embeddings-search-metric"]
    response = client.post(url, json={**query, "top_k": 1})
    assert response.status_code == 200
    assert [row["entity_uri"] for row in response.json()] == [METRIC]


def test_without_the_mark_every_answer_is_byte_identical_to_before(client: TestClient) -> None:
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert set(golden) == set(REQUESTS) - set(SAME_ANSWER)
    answers = {name: list(_answer(client, name)) for name in REQUESTS}
    assert METRIC in json.dumps(answers["search"]), "the unrestricted search still finds the governed metric"
    assert _ordered(answers) == _ordered({name: golden[SAME_ANSWER.get(name, name)] for name in REQUESTS})


@pytest.mark.parametrize("value", ["visible", "", "HIDDEN", "hidden "])
def test_only_the_exact_mark_hides(client: TestClient, value: str) -> None:
    """The proxy sends exactly 'hidden'; anything else reads as no mark (the ECS service sits behind the proxy)."""
    assert _ordered(_answer(client, "search", {"X-Coa-Governed-Metrics": value})) == _ordered(_answer(client, "search"))
