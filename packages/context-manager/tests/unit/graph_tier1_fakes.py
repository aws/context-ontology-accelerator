# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures and fakes shared by the graph Tier 1 tests: the affinity demo catalog, its values, the routes."""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import rdflib
import rdflib.plugins.sparql
from coa_serve.clients.sparql_clients import SparqlClientCache
from coa_serve.tier1.graph.catalog import GraphSegment
from coa_serve.tier1.graph.labels import LABEL_LIMIT, value_query
from coa_serve.tier2.sparql.firewall import NEPTUNE_HINTS, SPARQLFirewall

FIXTURES = Path(__file__).parents[1] / "fixtures" / "graph_tier1"
DEMO_GRAPH = Path(__file__).resolve().parents[4] / "packages/metric-graph/tests/fixtures/affinity/graph.nt"
API = "https://api.example.test/prod/"
NAMESPACE = "224f8966-246c-4d6f-beba-d601478660ee"
TOKEN = "Bearer eyJ.caller.token"
HOST = "db.cluster-abc.us-east-1.neptune.amazonaws.com"
DATA_GRAPH = "https://example.test/affinity/graph"
SCHEMA = "https://example.test/affinity/schema/"
ID = "https://example.test/affinity/id/"
# Neptune's server-side timeout hint: rdflib would read it as a triple pattern that matches nothing
_TIMEOUT_HINT = re.compile(rf"<{re.escape(NEPTUNE_HINTS)}Query> <{re.escape(NEPTUNE_HINTS)}queryTimeout> \d+ \.")


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


CATALOG_BODY = load("affinity_catalog.json")
VALUES: dict[str, list[str]] = load("affinity_values.json")["values"]
SAMPLES: list[dict[str, Any]] = load("structured_samples.json")["samples"]
ROUTE_REPLIES = json.loads((Path(__file__).parents[1] / "fixtures/structured_request/route_replies.json").read_text())[
    "replies"
]


def graph_source(*, queryable: bool = True, sub_type: str = "RDF_SPARQL") -> dict[str, Any]:
    return {
        "sourceId": "affinity_graph",
        "sourceSubType": sub_type,
        "queryable": queryable,
        "status": "APPROVED" if queryable else "REGISTERED",
        "configuration": json.dumps({"store": "neptune", "dataEndpoint": HOST, "dataNamedGraph": DATA_GRAPH}),
    }


@cache
def demo_graph() -> rdflib.Graph:
    """The affinity demo graph, metric-graph's tests/fixtures/affinity/graph.nt, parsed once."""
    if not DEMO_GRAPH.exists():
        pytest.skip(f"{DEMO_GRAPH} is not in the public mirror")
    return rdflib.Graph().parse(DEMO_GRAPH, format="nt")


def evaluate(sparql: str, extra: tuple[tuple[rdflib.term.Node, ...], ...] = ()) -> list[dict[str, str]]:
    """Run a firewall-scoped query on the demo graph held as the source's named graph, as flat string bindings.

    The query's ``FROM <graph>`` names the graph already in the dataset, so rdflib never loads anything.
    """
    dataset = rdflib.Dataset()
    named = dataset.graph(rdflib.URIRef(DATA_GRAPH))
    named += demo_graph()
    for triple in extra:
        named.add(triple)
    previous = rdflib.plugins.sparql.SPARQL_LOAD_GRAPHS
    rdflib.plugins.sparql.SPARQL_LOAD_GRAPHS = False
    try:
        rows = dataset.query(sparql)
        return [{str(k): str(v) for k, v in row.asdict().items()} for row in rows]
    finally:
        rdflib.plugins.sparql.SPARQL_LOAD_GRAPHS = previous


def demo_rows(segments: tuple[GraphSegment, ...]) -> dict[str, list[tuple[str, str | None]]]:
    """Each segment's values as the label read finds them in the demo graph."""
    firewall = SPARQLFirewall()
    rows = {}
    for segment in segments:
        safe = firewall.check(value_query(segment), named_graph=DATA_GRAPH, max_results=LABEL_LIMIT)
        var = segment.value_parameter.name
        rows[segment.name] = sorted((b[var], b.get("label")) for b in evaluate(safe.sparql))
    return rows


class FakeEndpoint:
    """A graph source's data endpoint that evaluates each query on the demo graph and records it."""

    def __init__(self, extra: tuple[tuple[rdflib.term.Node, ...], ...] = ()) -> None:
        self.extra = extra
        self.queries: list[tuple[str, int]] = []
        self.error: Exception | None = None

    async def query(self, sparql: str, *, max_results: int = 1000) -> list[dict[str, Any]]:
        self.queries.append((sparql, max_results))
        if self.error is not None:
            raise self.error
        return evaluate(_TIMEOUT_HINT.sub("", sparql), self.extra)[:max_results]

    async def ask(self, sparql: str) -> bool:
        raise AssertionError("the label read never asks")

    async def construct(self, sparql: str) -> list[dict[str, str]]:
        raise AssertionError("the label read never constructs")

    async def close(self) -> None:
        return None


def registry(source: dict[str, Any] | None = None) -> MagicMock:
    reg = MagicMock()
    reg.find_sole_graph_source = AsyncMock(return_value=graph_source() if source is None else source)
    return reg


def client_cache(endpoint: FakeEndpoint) -> SparqlClientCache:
    return SparqlClientCache(factory=lambda config: endpoint)


class Route:
    """The deployed metric API stand-in: the catalog GET and the EvaluateMetrics POST, recording each request."""

    def __init__(
        self,
        catalog: Any = None,
        catalog_status: int = 200,
        answers: dict[str, Any] | None = None,
        catalog_timeouts: int = 0,
    ) -> None:
        """``catalog_timeouts`` is how many catalog reads time out first, as a cold route does."""
        self.catalog = CATALOG_BODY if catalog is None else catalog
        self.catalog_status = catalog_status
        self.answers = answers or {}
        self.catalog_timeouts = catalog_timeouts
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "GET":
            if self.catalog_timeouts:
                self.catalog_timeouts -= 1
                raise httpx.ReadTimeout("cold catalog route", request=request)
            return httpx.Response(self.catalog_status, json=self.catalog)
        call = json.loads(request.content)
        status, body = self.answers.get(json.dumps(call, sort_keys=True), (200, {"status": "ok", "value": 9}))
        return httpx.Response(status, json=body)

    def posted(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.method == "POST"]
