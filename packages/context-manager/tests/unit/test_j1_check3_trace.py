# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A Tier 1 graph answer shows the SPARQL that ran and who it ran as.

The executed SPARQL of the governed EvaluateMetrics route is the caller's own metric body with its bound values. It
follows main's artifact gates: it is shown only when the caller asked for it and holds viewOntology (SQL needs
viewSource; the orchestrator decides and passes ``include_sql`` / ``include_sparql``). The route authorizes the
caller's own token with the definition view's Cedar action, so an unauthorised caller gets a refusal and no query.

The shared trace fixture is recorded by the code it pins: WRITE_TRACE_FIXTURE=1 rewrites it and fails the test, so
the review of its diff is the check.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
from coa_serve import structured_request
from coa_serve.exceptions import ServeError
from coa_serve.models import InvokeRequest
from coa_serve.step_ids import StepId
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

API = "https://api.example.test/prod/"
REPLIES = json.loads((Path(__file__).parents[1] / "fixtures/structured_request/route_replies.json").read_text())[
    "replies"
]
TOKEN = "Bearer eyJ.caller.token"
PROFILE = {"userId": "3f2a9c1e-sub", "email": "alice@example.com"}
NAMESPACE = "55b0d5f3-72aa-4c02-850f-901ccb2140b0"


class _Route:
    def __init__(self, status: int, body: object) -> None:
        self.status, self.body, self.requests = status, body, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


async def _resolve(
    name: str,
    *,
    options: dict | None = None,
    status: int = 200,
    body: object = None,
    include_sql: bool = False,
    include_sparql: bool = False,
):
    route = _Route(status, REPLIES[name]["body"] if body is None else body)
    client = structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(route))
    request = InvokeRequest(
        query="How many households have a YouTube affinity above 0.8?",
        namespace=NAMESPACE,
        profile=PROFILE,
        options=options or {"mode": "standard"},
    )
    trace = TraceCollector()
    response = await structured_request.resolve(
        client, request, REPLIES[name]["call"], TOKEN, trace, include_sql=include_sql, include_sparql=include_sparql
    )
    return response.result, trace, route


def _evaluate_step(trace: TraceCollector):
    return next(s for s in trace.steps if s.step == StepId.T1_EVALUATE)


async def test_a_graph_answer_shows_the_executed_sparql_when_the_gate_allows():
    # the SPARQL follows main's artifact gate (opt-in and viewOntology); there is no graph exception.
    result, _, _ = await _resolve("graph_single", include_sparql=True)
    assert result.sparql_generated == REPLIES["graph_single"]["body"]["query"]
    assert result.query_used is None


async def test_a_sql_answer_stays_withheld_without_debug():
    result, _, _ = await _resolve("sql_single")
    assert result.query_used is None and result.sparql_generated is None


async def test_a_sql_answer_is_shown_with_debug_as_before():
    result, _, _ = await _resolve("sql_single", include_sql=True)
    assert result.query_used == REPLIES["sql_single"]["body"]["query"]


async def test_a_refused_graph_call_shows_no_query():
    result, _, _ = await _resolve("graph_refusal")
    assert result.sparql_generated is None and result.query_used is None


async def test_the_answer_and_its_evaluate_step_name_the_principal():
    result, trace, _ = await _resolve("graph_single")
    assert result.metadata["principal"] == "alice@example.com"
    assert _evaluate_step(trace).detail["principal"] == "alice@example.com"


@pytest.mark.parametrize("status", [401, 403])
async def test_an_unauthorised_caller_gets_an_error_and_no_query(status: int):
    with pytest.raises(ServeError):
        await _resolve("graph_single", status=status, body={"message": "denied"})


async def test_the_route_is_called_with_the_caller_token_unchanged():
    _, _, route = await _resolve("graph_single")
    assert [r.headers["authorization"] for r in route.requests] == [TOKEN]


# --- The serve -> web trace contract, one fixture both sides read ------------------------------------

FIXTURE = Path(__file__).parents[4] / "tests/unit/fixtures/tier1-graph-answer-trace.json"


async def _graph_tier1_result() -> dict:
    """The graph route answers a sample question in the Playground response shape, with durations zeroed."""
    from coa_serve.tier1.graph.catalog import GraphCatalogReader
    from coa_serve.tier1.graph.labels import GraphLabelReader
    from coa_serve.tier1.graph.route import GraphTier1

    from .graph_tier1_fakes import API as GT1_API
    from .graph_tier1_fakes import NAMESPACE as GT1_NAMESPACE
    from .graph_tier1_fakes import ROUTE_REPLIES, SAMPLES, FakeEndpoint, client_cache, registry
    from .graph_tier1_fakes import TOKEN as GT1_TOKEN
    from .graph_tier1_fakes import Route as GT1Route

    replies = (ROUTE_REPLIES["graph_single"], ROUTE_REPLIES["graph_grouped"])
    route = GT1Route(answers={json.dumps(r["call"], sort_keys=True): (200, r["body"]) for r in replies})
    client = structured_request.EvaluateMetricsClient(GT1_API, transport=httpx.MockTransport(route))
    graph = GraphTier1(
        client, GraphCatalogReader(client), GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint()))
    )
    request = InvokeRequest(
        query=SAMPLES[0]["question"], namespace=GT1_NAMESPACE, profile=PROFILE, options={"mode": "standard"}
    )
    # An answer the artifact gate allows (the demo user, opted in): the console shows its SPARQL.
    outcome = await graph.resolve(request, GT1_TOKEN, TraceCollector(), include_sql=True, include_sparql=True)
    assert outcome.response is not None
    result = outcome.response.model_dump(by_alias=True, exclude_none=True, mode="json")["result"]
    for step in result["trace"]:
        step["durationMs"] = 0
    return {"question": SAMPLES[0]["question"], "result": result}


async def test_the_shared_trace_fixture_is_what_serve_returns():
    """RationalePanel's trace-contract test renders this file; if serve's trace fields change, this fails first."""
    produced = await _graph_tier1_result()
    if os.environ.get("WRITE_TRACE_FIXTURE") == "1":
        FIXTURE.write_text(json.dumps(produced, indent=2, sort_keys=True) + "\n")
        pytest.fail(f"rewrote {FIXTURE.name}: review the diff, then run again without WRITE_TRACE_FIXTURE")
    assert json.loads(FIXTURE.read_text()) == produced
