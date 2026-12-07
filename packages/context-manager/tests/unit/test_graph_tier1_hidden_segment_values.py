# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Through the whole Graph Tier 1 route, a value only a hidden segment holds reads as a value that does not exist.

The caller's grant names only the metric app_affinity_score_avg. A segment the grant hides, appChurnedHidden, reads
its values through its own pattern (a churnedApp edge), and only it holds the app "secretapp". If the route read that
segment's labels, "secretapp" would bind, and both an aggregate question and a count question about it would answer
or decline differently from a namespace without that segment, so the segment's values would be probeable.
"""

from __future__ import annotations

import copy

import httpx
import pytest
import rdflib
from coa_serve import structured_request
from coa_serve.models import InvokeRequest
from coa_serve.tier1.graph.catalog import GraphCatalogReader
from coa_serve.tier1.graph.labels import GraphLabelReader
from coa_serve.tier1.graph.route import GraphTier1
from coa_serve.trace import TraceCollector

from .graph_tier1_fakes import (
    API,
    CATALOG_BODY,
    ID,
    NAMESPACE,
    SCHEMA,
    TOKEN,
    FakeEndpoint,
    Route,
    client_cache,
    registry,
)

pytestmark = pytest.mark.unit

_GRANT = {"allowedMetrics": ["app_affinity_score_avg"]}
_SECRET = rdflib.URIRef(f"{ID}app/secretapp")
_EDGE = rdflib.URIRef(f"{ID}edge/secret-1")


def _body(*, hidden: bool) -> dict:
    body = copy.deepcopy(CATALOG_BODY)
    app = next(s for s in body["segments"] if s["name"] == "appAffinity")
    body["metrics"] = [
        {"metricId": "metric-1", "name": "app_affinity_score_avg", "measure": {"agg": "AVG", "field": "affinity.score"}}
    ]
    body["metricFilterFields"] = [
        {
            "metricId": "metric-1",
            "entityId": app["scope"]["entityId"],
            "field": "app",
            "entityClass": app["parameters"][0]["entityClass"],
        }
    ]
    if hidden:
        secret = copy.deepcopy(app)
        secret["segmentId"] = secret["name"] = "appChurnedHidden"
        secret["body"]["sparql"]["pattern"][0]["p"] = f"{SCHEMA}churnedApp"
        body["segments"].append(secret)
    return body


def _endpoint() -> FakeEndpoint:
    """The demo graph plus one household that churned from secretapp, reachable only by the hidden pattern."""
    household = rdflib.URIRef(f"{ID}household/secret-1")
    return FakeEndpoint(
        extra=(
            (household, rdflib.URIRef(f"{SCHEMA}churnedApp"), _EDGE),
            (_EDGE, rdflib.URIRef(f"{SCHEMA}target"), _SECRET),
            (_EDGE, rdflib.URIRef(f"{SCHEMA}score"), rdflib.Literal(0.9)),
            (_SECRET, rdflib.RDFS.label, rdflib.Literal("secretapp")),
        )
    )


async def _outcome(question: str, *, hidden: bool):
    route = Route(catalog=_body(hidden=hidden))
    client = structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(route))
    labels = GraphLabelReader(registry(), client_cache=client_cache(_endpoint()))
    graph = GraphTier1(client, GraphCatalogReader(client), labels)
    trace = TraceCollector()
    outcome = await graph.resolve(InvokeRequest(query=question, namespace=NAMESPACE, profile=_GRANT), TOKEN, trace)
    step = next(s for s in trace.steps if s.step == "t1.graph_match")
    return outcome.response is not None, step.status, step.detail.get("reason"), route.posted()


@pytest.mark.parametrize(
    "question",
    ["What is the average secretapp app affinity score?", "How many households are secretapp fans?"],
)
async def test_a_value_only_a_hidden_segment_holds_reads_as_missing(question: str) -> None:
    assert await _outcome(question, hidden=True) == await _outcome(question, hidden=False)
