# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 reads the graph source's values only for a caller whose table and column grant covers that source.

Serve reads the labels under its own identity, and keeps them in one cache per namespace. A caller whose grant names
the graph source by its id the way Tier 2 reads it (a ``tableAllowlist`` that names it, no ``columnDenylist`` entry
for it) shares that cache; a caller it does not cover gets no values, whether or not they are cached, and the decline
says why. A caller with no table or column restriction reads as before.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from coa_serve import structured_request
from coa_serve.models import InvokeRequest
from coa_serve.tier1.graph.catalog import GraphCatalogReader, parse_catalog
from coa_serve.tier1.graph.labels import GRANT_RESTRICTED, NO_NAMED_GRAPH, SOURCE_UNREADABLE, GraphLabelReader
from coa_serve.tier1.graph.route import GraphTier1
from coa_serve.trace import TraceCollector

from .graph_tier1_fakes import (
    API,
    CATALOG_BODY,
    NAMESPACE,
    SAMPLES,
    TOKEN,
    FakeEndpoint,
    Route,
    client_cache,
    graph_source,
    registry,
)

pytestmark = pytest.mark.unit

_PLATFORM = "coa-platform.cluster-abc.us-east-1.neptune.amazonaws.com"
SOURCE_ID = "affinity_graph"


@pytest.fixture(autouse=True)
def _platform_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEPTUNE_ENDPOINT", _PLATFORM)


def _reader(endpoint: FakeEndpoint) -> GraphLabelReader:
    return GraphLabelReader(registry(), client_cache=client_cache(endpoint))


@pytest.mark.parametrize(
    "profile",
    [None, {}, {"tableAllowlist": ["Affinity_Graph"]}, {"columnDenylist": {"orders": ["amount"]}},
     {"columnDenylist": {SOURCE_ID: []}}],
    ids=["no-profile", "no-restriction", "allowlist-names-it", "denylist-elsewhere", "empty-denylist-entry"],
)  # fmt: skip
async def test_a_caller_the_grant_covers_reads_the_values(profile: dict | None) -> None:
    endpoint = FakeEndpoint()
    index = await _reader(endpoint).index(NAMESPACE, parse_catalog(CATALOG_BODY).segments[:1], profile=profile)
    assert index.values() and not index.unread
    assert len(endpoint.queries) == 1


@pytest.mark.parametrize(
    "profile",
    [{"tableAllowlist": ["orders"]}, {"tableAllowlist": []}, {"columnDenylist": {SOURCE_ID: ["https://x.test/p"]}},
     {"columnDenylist": ["affinity_graph"]}, {"tableAllowlist": "affinity_graph"}],
    ids=["allowlist-leaves-it-out", "nothing-allowed", "denied-on-the-source", "malformed-denylist",
         "malformed-allowlist"],
)  # fmt: skip
async def test_a_caller_the_grant_does_not_cover_gets_no_values_even_when_cached(profile: dict) -> None:
    endpoint = FakeEndpoint()
    reader = _reader(endpoint)
    segments = parse_catalog(CATALOG_BODY).segments[:1]
    assert (await reader.index(NAMESPACE, segments)).values()  # an unrestricted caller fills the cache
    index = await reader.index(NAMESPACE, segments, profile=profile)
    assert index.values() == frozenset()
    assert index.unread == GRANT_RESTRICTED
    assert len(endpoint.queries) == 1


def _without_named_graph() -> dict:
    config = {"store": "neptune", "dataEndpoint": "db.cluster-abc.us-east-1.neptune.amazonaws.com"}
    return dict(graph_source(), configuration=json.dumps(config))


@pytest.mark.parametrize(
    ("lookup", "unread"),
    [
        (RuntimeError("registry outage"), SOURCE_UNREADABLE),
        (None, GRANT_RESTRICTED),
        (_without_named_graph(), NO_NAMED_GRAPH),
     (dict(graph_source(), configuration="{not json"), GRANT_RESTRICTED)],
    ids=["registry-outage", "no-source", "no-named-graph", "invalid-configuration"],
)  # fmt: skip
async def test_a_restricted_caller_gets_no_values_when_the_source_cannot_be_checked(
    lookup: Exception | dict | None, unread: str
) -> None:
    """The grant is checked against the source; with no source to check it against, even cached values stay unread."""
    endpoint = FakeEndpoint()
    reg = registry()
    reg.find_sole_graph_source = AsyncMock(side_effect=[graph_source(), lookup])
    reader = GraphLabelReader(reg, client_cache=client_cache(endpoint))
    segments = parse_catalog(CATALOG_BODY).segments[:1]
    assert (await reader.index(NAMESPACE, segments)).values()  # an unrestricted caller fills the cache
    index = await reader.index(NAMESPACE, segments, profile={"tableAllowlist": [SOURCE_ID]})
    assert index.values() == frozenset()
    assert index.unread == unread
    assert len(endpoint.queries) == 1


async def test_a_source_with_an_invalid_configuration_reads_no_values() -> None:
    endpoint = FakeEndpoint()
    reader = GraphLabelReader(
        registry(dict(graph_source(), configuration="{not json")), client_cache=client_cache(endpoint)
    )
    index = await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments[:1])
    assert index.values() == frozenset()
    assert endpoint.queries == []


async def test_the_route_reads_the_values_under_the_callers_grant() -> None:
    route = Route(answers={})
    client = structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(route))
    endpoint = FakeEndpoint()
    graph = GraphTier1(client, GraphCatalogReader(client), _reader(endpoint))
    request = InvokeRequest(query=SAMPLES[0]["question"], namespace=NAMESPACE, profile={"tableAllowlist": ["orders"]})
    outcome = await graph.resolve(request, TOKEN, TraceCollector())
    assert outcome.response is None
    assert endpoint.queries == []
    assert route.posted() == []
