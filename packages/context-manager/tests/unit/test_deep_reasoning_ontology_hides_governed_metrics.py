# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deep reasoning's ontology lookup never reads the governed-metrics graph.

Governed metrics are stored as ``owl:Class`` subjects labelled with the metric's name, which is exactly the shape the
lookup reads as node types. It usually scopes to the graphs anchored by ``owl:Ontology``, which leaves the governed
graph out, but it falls back to the whole namespace prefix (more than eight graphs, or a failed or empty resolve),
and a governed graph could carry an anchor. Its result is cached per namespace and shared by every caller, so the
lookup always leaves the governed graph out: a node-type list has no use for metrics. Here the source's real SPARQL
runs on a local engine (rdflib).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import pytest
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID
from coa_serve.tier3.agentic.ontology.source import OntologyGraphSource
from rdflib import Dataset, Literal, URIRef
from rdflib.namespace import OWL, RDF, RDFS

pytestmark = pytest.mark.unit

TEMPLATE = "https://ontology-workbench.local/{namespace}"
NS = "ns-1"
GOVERNED = f"https://ontology-workbench.local/{NS}/{quote(GOVERNED_METRICS_ONTOLOGY_ID, safe='')}"


class _Local:
    def __init__(self, data: Dataset) -> None:
        self.data = data

    async def query(self, sparql: str, **_: Any) -> list[dict[str, str]]:
        return [{str(k): str(v) for k, v in row.asdict().items()} for row in self.data.query(sparql)]


def _dataset(ontology_anchored: bool, governed_anchored: bool) -> Dataset:
    data = Dataset()
    ontology = data.graph(URIRef(f"https://ontology-workbench.local/{NS}/sales"))
    customer = URIRef("https://example.test/schema/Customer")
    ontology.add((customer, RDF.type, OWL.Class))
    ontology.add((customer, RDFS.label, Literal("Customer")))
    if ontology_anchored:
        ontology.add((URIRef("https://example.test/schema"), RDF.type, OWL.Ontology))
    governed = data.graph(URIRef(GOVERNED))
    metric = URIRef(f"urn:coa:{NS}:metric:secret_margin")
    governed.add((metric, RDF.type, OWL.Class))
    governed.add((metric, RDFS.label, Literal("secret_margin")))
    if governed_anchored:
        governed.add((URIRef("urn:coa:governed"), RDF.type, OWL.Ontology))
    return data


@pytest.mark.parametrize(
    ("ontology_anchored", "governed_anchored"),
    [(False, False), (True, True)],
    ids=["prefix-fallback", "governed-graph-anchored"],
)
async def test_the_ontology_lookup_has_no_governed_metric_node_type(
    ontology_anchored: bool, governed_anchored: bool
) -> None:
    source = OntologyGraphSource(_Local(_dataset(ontology_anchored, governed_anchored)), graph_uri_template=TEMPLATE)
    ontology = await source.load(NS)
    assert "Customer" in ontology.node_types
    assert "secret_margin" not in ontology.node_types
