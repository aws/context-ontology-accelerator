# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve grant identity resolution against real, namespace-scoped SPARQL envelope/projection graphs."""

from __future__ import annotations

import json

import pytest
from coa_common.constants import GOVERNED_VOCAB_URI, governed_envelope_graph
from coa_common.governed_model.ids import derived_ulid
from coa_serve.metric_grant_names import resolve_names
from rdflib import Dataset, Literal, URIRef
from rdflib.namespace import RDFS

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
ID = "01K00000000000000000000000"


class LocalGraph:
    def __init__(self) -> None:
        self.dataset = Dataset()

    def envelope(self, namespace: str, key: str, kind: str, name: str) -> None:
        graph = self.dataset.graph(URIRef(governed_envelope_graph(namespace)))
        subject = URIRef(f"urn:object:{namespace}:{key}")
        for predicate, value in {
            "governedKey": key,
            "governedKind": kind,
            "governedEnvelope": json.dumps(
                {"formatVersion": 1, "revision": 1, "kind": kind, "document": {"name": name}}
            ),
        }.items():
            graph.add((subject, URIRef(GOVERNED_VOCAB_URI + predicate), Literal(value)))

    async def query(self, sparql: str, *, max_results: int = 1000) -> list[dict]:
        rows = self.dataset.query(sparql)
        return [{str(key): str(value) for key, value in row.asdict().items()} for row in rows][:max_results]


@pytest.mark.parametrize("object_id", [ID, "metric_key"])
async def test_governed_id_resolves_only_its_current_namespace_name(object_id: str) -> None:
    graph = LocalGraph()
    graph.envelope("NS", object_id, "metric", "current_name")
    graph.envelope("OTHER", object_id, "metric", "private_other_name")
    assert await resolve_names([object_id], "NS", graph) == ["current_name"]


async def test_segment_id_never_becomes_a_metric_alias() -> None:
    graph = LocalGraph()
    graph.envelope("NS", ID, "segment", "same_name")
    assert await resolve_names([ID], "NS", graph) == []


async def test_unknown_or_other_namespace_ids_add_no_authority() -> None:
    graph = LocalGraph()
    graph.envelope("OTHER", ID, "metric", "private_other_name")
    assert await resolve_names([ID], "NS", graph) == []


async def test_legacy_projection_id_resolves_in_the_metric_graph_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_URI_TEMPLATE", "https://graph.example/{namespace}")
    graph = LocalGraph()
    name = "revenue"
    key = derived_ulid("coa:metric-store-metric", "NS", name)
    for uri, label in [
        ("https://graph.example/NS/urn%3Acoa%3Avocab%23GovernedMetrics", name),
        ("https://graph.example/NS/imported-ontology", "private_ontology_name"),
    ]:
        target = graph.dataset.graph(URIRef(uri))
        subject = URIRef(f"urn:object:{label}")
        target.add((subject, RDFS.label, Literal(label)))
        target.add((subject, RDFS.subClassOf, URIRef(GOVERNED_VOCAB_URI + "GovernedMetric")))
    assert await resolve_names([key], "NS", graph) == [name]


async def test_large_name_or_key_grant_uses_one_bounded_identity_read() -> None:
    from unittest.mock import AsyncMock

    graph = AsyncMock()
    graph.query.return_value = []
    assert await resolve_names([f"metric_key_{index}" for index in range(1000)], "NS", graph) == []
    graph.query.assert_awaited_once()
    assert graph.query.call_args.kwargs["max_results"] == 2001
