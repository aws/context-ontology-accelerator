# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The exact SPARQL text and prompt each T-Box builder produces, pinned by digest.

Both builders share one class body and differ only in how they scope a query to the namespace's graphs. A change
to either builder's query text, or to what reaches the prompt, changes a digest here: re-pin only on purpose.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from coa_common.constants import VOCAB_URI, StructuredBackend
from coa_serve.tier2.ontop.tbox_context import TBoxContextBuilder
from coa_serve.tier2.ontop.types import VectorHit
from coa_serve.tier2.sparql.native_context import NativeTBoxContextBuilder
from rdflib import OWL, RDF, RDFS, XSD, Dataset, Literal, Namespace, URIRef

pytestmark = pytest.mark.unit

_TEMPLATE = "https://ontology-workbench.local/{namespace}"
_NS = "ns-golden"
_PREFIX = "https://ontology-workbench.local/ns-golden/"
EX = Namespace("http://example.org/o#")
COA = Namespace(VOCAB_URI)
_GRAPHS = {"none": None, "one": [f"{_PREFIX}core"], "two": [f"{_PREFIX}core", f"{_PREFIX}graph"]}
_HITS = [
    VectorHit(type="ontology_class", score=0.9, entity_id="Order", uri=str(EX.Order)),
    VectorHit(type="ontology_class", score=0.8, entity_id="Genre", uri=str(EX.Genre)),
    VectorHit(type="ontology_property", score=0.7, entity_id="amount", uri=str(EX.amount)),
    VectorHit(type="ontology_property", score=0.6, entity_id="genreName", uri=str(EX.genreName)),
]


def _dataset() -> Dataset:
    ds = Dataset()
    for module, backend, classes, edges, columns in (
        ("core", None, [("Customer", None), ("Order", "Customer")], [("placedBy", "Order", "Customer")], ["amount"]),
        ("graph", "RDF_SPARQL", [("Media", None), ("Genre", "Media")], [("ofGenre", "Media", "Genre")], ["genreName"]),
    ):
        g = ds.graph(URIRef(f"{_PREFIX}{module}"))
        g.add((URIRef(f"http://example.org/{module}"), RDF.type, OWL.Ontology))
        resources = [(name, OWL.Class, {COA.isMapped: Literal(True)}) for name, _ in classes]
        resources += [(name, OWL.ObjectProperty, {RDFS.domain: EX[d], RDFS.range: EX[r]}) for name, d, r in edges]
        resources += [
            (name, OWL.DatatypeProperty, {RDFS.domain: EX[classes[1][0]], RDFS.range: XSD.string}) for name in columns
        ]
        for name, kind, extra in resources:
            for predicate, value in {RDF.type: kind, RDFS.label: Literal(name), **extra}.items():
                g.add((EX[name], predicate, value))
        for name, parent in classes:
            if backend:
                g.add((EX[name], COA.queryBackend, Literal(backend)))
            if parent:
                g.add((EX[name], RDFS.subClassOf, EX[parent]))
    return ds


class _RecordingClient:
    def __init__(self) -> None:
        self.ds = _dataset()
        self.transcript: list[Any] = []

    async def query(self, sparql: str) -> list[dict[str, str]]:
        rows = sorted(
            ({k: str(v) for k, v in row.asdict().items()} for row in self.ds.query(sparql)),
            key=lambda row: json.dumps(row, sort_keys=True),
        )
        self.transcript.append([sparql, rows])
        return rows


async def _transcript(builder_cls: type[TBoxContextBuilder], backend: StructuredBackend, graphs: str) -> str:
    client = _RecordingClient()
    builder = builder_cls(client, _TEMPLATE)
    iris = _GRAPHS[graphs]
    results = [
        await builder._try_full_namespace_context(_NS, iris, backend),
        await builder._fetch_ontology_context(_HITS, _NS, iris, backend),
        await builder._fetch_by_entities("order genre", _NS, iris, backend),
        await builder._fetch_object_properties(_NS, iris, [str(EX.Order), str(EX.Media)], backend),
    ]
    if graphs == "two":
        context = await builder.build(_HITS, _NS, query="order genre", backend=backend)
        results.append(builder.format_for_prompt(context, _NS))
    return json.dumps([client.transcript, results], sort_keys=True, default=str)


# The "two" digests follow the current prompt: a term whose label only restates its own name is listed without
# ``(label: ...)``. Queries and the rest of the prompt are as before.
_GOLDEN = {
    "TBoxContextBuilder/SQL/none": "db38f16bb96950f2",
    "TBoxContextBuilder/SQL/one": "9ead46fcdade2c04",
    "TBoxContextBuilder/SQL/two": "a41a0e88f2f3a70f",
    "TBoxContextBuilder/RDF_SPARQL/none": "2c87c25ec033f251",
    "TBoxContextBuilder/RDF_SPARQL/one": "4f7b616d23ab7963",
    "TBoxContextBuilder/RDF_SPARQL/two": "67e8124a814e2c1d",
    "NativeTBoxContextBuilder/SQL/none": "706703f55c221944",
    "NativeTBoxContextBuilder/SQL/one": "5518f360aefce803",
    "NativeTBoxContextBuilder/SQL/two": "5beb0ed701485340",
    "NativeTBoxContextBuilder/RDF_SPARQL/none": "365878959b2e8071",
    "NativeTBoxContextBuilder/RDF_SPARQL/one": "2eba145a6c97d1d1",
    "NativeTBoxContextBuilder/RDF_SPARQL/two": "1ede31ef5ebc22fa",
}


@pytest.mark.parametrize("graphs", list(_GRAPHS))
@pytest.mark.parametrize("backend", list(StructuredBackend))
@pytest.mark.parametrize("builder_cls", [TBoxContextBuilder, NativeTBoxContextBuilder])
async def test_query_text_and_prompt_are_unchanged(builder_cls, backend, graphs) -> None:
    text = await _transcript(builder_cls, backend, graphs)
    digest = hashlib.sha256(text.encode()).hexdigest()[:16]
    assert digest == _GOLDEN[f"{builder_cls.__name__}/{backend.value}/{graphs}"], text
