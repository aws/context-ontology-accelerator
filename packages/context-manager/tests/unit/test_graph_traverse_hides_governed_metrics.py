# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A caller whose grant declares allowedMetrics can't read metric names through the graph traverse route.

The traverse runs under the namespace's graph prefix, which also covers the governed-metrics graph, so its
incoming-edge arm would return a governed metric that points at the seed class. For a caller whose grant declares
``allowedMetrics`` the traverse leaves that graph out, permitted metrics included, as the ontology reads do for the
same caller. A caller with no such grant runs the same query text as before.

The traverser's real SPARQL runs here on a local engine (rdflib) over two named graphs: an ontology graph with the
class ``Customer``, and the governed-metrics graph with the metric ``secret_margin`` pointing at it.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote

import pytest
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID
from coa_serve.role_resolver import ResolvedProfile
from coa_serve.schema_visibility import FULL_VISIBILITY
from coa_serve.tier3.graph_traverser import GraphTraverser
from rdflib import Dataset, Literal, URIRef
from rdflib.namespace import OWL, RDF, RDFS

pytestmark = pytest.mark.unit

TEMPLATE = "https://ontology-workbench.local/{namespace}"
NS = "ns-1"
CUSTOMER = URIRef("https://example.test/schema/Customer")
METRIC = URIRef(f"urn:coa:{NS}:metric:secret_margin")


def _dataset() -> Dataset:
    data = Dataset()
    ontology = data.graph(URIRef(f"https://ontology-workbench.local/{NS}/sales"))
    ontology.add((ontology.identifier, RDF.type, OWL.Ontology))
    ontology.add((CUSTOMER, RDFS.subClassOf, URIRef("urn:demo:Person")))
    ontology.add((CUSTOMER, RDF.type, RDFS.Class))
    ontology.add((CUSTOMER, RDFS.label, Literal("Customer")))
    governed = data.graph(
        URIRef(f"https://ontology-workbench.local/{NS}/{quote(GOVERNED_METRICS_ONTOLOGY_ID, safe='')}")
    )
    governed.add((METRIC, RDF.type, URIRef("urn:coa:vocab#GovernedMetric")))
    governed.add((METRIC, RDFS.label, Literal("secret_margin")))
    governed.add((METRIC, URIRef("urn:coa:vocab#ontologyConcept"), CUSTOMER))
    return data


class _LocalGraph:
    """The Neptune client's ``query`` over a local dataset: flat ``{var: value}`` rows."""

    def __init__(self) -> None:
        self.data, self.queries = _dataset(), []

    async def query(self, sparql: str, **_: Any) -> list[dict[str, str]]:
        self.queries.append(sparql)
        return [{str(k): str(v) for k, v in row.asdict().items()} for row in self.data.query(sparql)]


def _names(entities: list[Any]) -> set[str]:
    return {e.label for e in entities} | {r["target_label"] for e in entities for r in e.relationships}


@pytest.mark.parametrize("max_hops", [1, 2])
async def test_a_restricted_traverse_names_no_governed_metric(max_hops: int) -> None:
    graph = _LocalGraph()
    traverser = GraphTraverser(graph, graph_uri_template=TEMPLATE)
    shown = await traverser.traverse_from_uris([str(CUSTOMER)], NS, max_hops=max_hops)
    hidden = await traverser.traverse_from_uris([str(CUSTOMER)], NS, max_hops=max_hops, hide_governed=True)
    assert "secret_margin" in _names(shown)  # the leak is real for an unrestricted caller
    assert "secret_margin" not in _names(hidden)
    assert "secret_margin" not in str([e.uri for e in hidden])


async def test_an_unrestricted_traverse_runs_the_same_query_text_as_before() -> None:
    graph = _LocalGraph()
    traverser = GraphTraverser(graph, graph_uri_template=TEMPLATE)
    await traverser.traverse_from_uris([str(CUSTOMER)], NS)
    await traverser.traverse_from_uris([str(CUSTOMER)], NS, hide_governed=False)
    assert graph.queries[0] == graph.queries[1]
    assert quote(GOVERNED_METRICS_ONTOLOGY_ID, safe="") not in graph.queries[0]


async def _route(profile: ResolvedProfile) -> dict:
    from coa_serve import main

    orchestrator = MagicMock()
    orchestrator.schema_visibility.return_value = FULL_VISIBILITY
    orchestrator._knowledge_retriever._graph = GraphTraverser(_LocalGraph(), graph_uri_template=TEMPLATE)
    payload = {"action": "graphTraverse", "namespace": NS, "options": {"startUri": str(CUSTOMER)}}
    with (
        patch.object(main, "_orchestrator", orchestrator),
        patch.object(main, "_ensure_initialized", AsyncMock(return_value=None)),
        patch.object(main, "_sources_registry", None),
        patch.object(main, "_authorize_namespace_access", AsyncMock(return_value=(profile, None))),
    ):
        (response,) = [result async for result in main.invoke(payload, None)]
        return response


@pytest.mark.parametrize(
    ("allowed", "hide"),
    [(["revenue"], True), ([], True), (None, False)],
    ids=["a-list", "an-empty-list", "no-list"],
)
async def test_the_route_hides_the_governed_graph_from_a_caller_with_an_allowed_metrics_list(
    allowed: list[str] | None, hide: bool
) -> None:
    response = await _route(ResolvedProfile(user_id="ana", groups=[], allowed_metrics=allowed))
    assert response["statusCode"] == 200, response
    uris = {entity["uri"] for entity in response["entities"]}
    assert "urn:demo:Person" in uris
    assert (str(METRIC) in uris) is (not hide)
    assert ("secret_margin" in str(response["relationships"])) is (not hide)
