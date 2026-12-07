# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Orchestrator routing for graph Tier 1.

The graph route runs first on any namespace whose backends include RDF_SPARQL; Tier 1's SQL steps run only where
there is a SQL backend. On a mixed namespace the SQL steps run exactly as before when the graph route recognises
nothing. Without a graph route nothing changes: a graph-only namespace skips Tier 1, as on main.
"""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from coa_common.constants import StructuredBackend
from coa_serve import structured_request
from coa_serve.clients.sources_registry import SourceComposition
from coa_serve.exceptions import NoResultError
from coa_serve.models import ConfidenceScore, InvokeRequest, InvokeResponse, QueryResult
from coa_serve.orchestrator import Orchestrator
from coa_serve.tier1.graph.catalog import GraphCatalogReader
from coa_serve.tier1.graph.labels import GraphLabelReader
from coa_serve.tier1.graph.route import GraphOutcome, GraphTier1
from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier1.metric_types import GRAPH_MATCH_SOURCE, DeclinedMetricContext
from coa_serve.tier3.knowledge_retriever import Tier3Result
from coa_serve.trace import TraceCollector

from .graph_tier1_fakes import API, NAMESPACE, SAMPLES, TOKEN, FakeEndpoint, Route, client_cache, registry
from .test_orchestrator_fragment import _fragment_orch
from .tier1_test_stubs import StubLLM

pytestmark = pytest.mark.unit

SQL, GRAPH = StructuredBackend.SQL, StructuredBackend.RDF_SPARQL
ANSWER = InvokeResponse(result=QueryResult(tier=1, confidence=ConfidenceScore(score=1.0, rationale="graph"), trace=[]))
DECLINED = DeclinedMetricContext(
    metric_id="appAffinity",
    metric_name="appAffinity",
    sql_template="Segment appAffinity ...",
    unhandled_qualifier="unrecognised term 'tiktok'",
    match_source=GRAPH_MATCH_SOURCE,
)


def _composition(*backends: StructuredBackend) -> MagicMock:
    reg = MagicMock()
    reg.get_source_composition = AsyncMock(
        return_value=SourceComposition(
            has_structured_source=bool(backends), has_unstructured_source=False, structured_backends=frozenset(backends)
        )
    )
    return reg


def _graph(outcome: GraphOutcome) -> MagicMock:
    graph = MagicMock()
    graph.resolve = AsyncMock(return_value=outcome)
    return graph


def _orchestrator(*backends: StructuredBackend, graph=None) -> tuple[Orchestrator, dict]:
    metric_resolver = MagicMock()
    metric_resolver.match = AsyncMock(return_value=MetricMatch(found=False))
    metric_resolver.list_all = MagicMock(return_value=[])
    tier2 = MagicMock()
    tier2.resolve = AsyncMock(return_value=None)
    knowledge = AsyncMock()
    knowledge.lexical_enabled = False
    knowledge.resolve.return_value = Tier3Result(
        synthesized_answer="tier 3", supporting_content=(), graph_context=(), confidence=0.5
    )
    orch = Orchestrator(
        metric_resolver=metric_resolver,
        knowledge_retriever=knowledge,
        structured_query_tier=tier2,
        sources_registry=_composition(*backends) if backends else None,
        graph_tier1=graph,
    )
    return orch, {"metric_resolver": metric_resolver, "tier2": tier2, "knowledge": knowledge}


def _declined_forwarded(parts: dict) -> DeclinedMetricContext | None:
    context = parts["tier2"].resolve.call_args.args[2]
    return context.declined_metric


class TestGraphOnlyNamespace:
    async def test_an_answer_from_the_graph_route_is_the_response(self):
        graph = _graph(GraphOutcome(response=ANSWER))
        orch, parts = _orchestrator(GRAPH, graph=graph)
        request = InvokeRequest(query="q", namespace="ns-graph")
        response = await orch.resolve(request, authorization=TOKEN)
        assert response is ANSWER
        assert graph.resolve.await_args.args[:2] == (request, TOKEN)
        parts["metric_resolver"].match.assert_not_called()
        parts["tier2"].resolve.assert_not_called()

    async def test_a_graph_decline_goes_to_tier2_with_its_segments_and_never_to_the_sql_matcher(self):
        orch, parts = _orchestrator(GRAPH, graph=_graph(GraphOutcome(declined=DECLINED)))
        await orch.resolve(InvokeRequest(query="q", namespace="ns-graph"), authorization=TOKEN)
        parts["metric_resolver"].match.assert_not_called()
        assert _declined_forwarded(parts) is DECLINED

    async def test_nothing_recognised_still_skips_the_sql_matcher(self):
        orch, parts = _orchestrator(GRAPH, graph=_graph(GraphOutcome()))
        await orch.resolve(InvokeRequest(query="q", namespace="ns-graph"), authorization=TOKEN)
        parts["metric_resolver"].match.assert_not_called()
        assert _declined_forwarded(parts) is None

    async def test_without_a_graph_route_nothing_changes(self):
        orch, parts = _orchestrator(GRAPH)
        await orch.resolve(InvokeRequest(query="q", namespace="ns-graph"))
        parts["metric_resolver"].match.assert_not_called()
        parts["tier2"].resolve.assert_awaited_once()

    async def test_without_a_graph_route_tier1_is_gated_out_as_on_main(self):
        """Graph Tier 1 off: Tier 1 is skipped as having no SQL backend, and is traced so."""
        orch, parts = _orchestrator(GRAPH)
        trace = TraceCollector()
        await orch.resolve(InvokeRequest(query="q", namespace="ns-graph"), trace=trace)
        (routing,) = [s for s in trace.steps if s.step == "routing.select"]
        assert routing.detail["skipped"] == ["tier1", "tier3_vector_search"]
        parts["metric_resolver"].list_all.assert_not_called()  # Tier 3 gets no metric definitions, as on main


class TestMixedNamespace:
    async def test_nothing_recognised_falls_through_to_the_sql_steps(self):
        graph = _graph(GraphOutcome())
        orch, parts = _orchestrator(SQL, GRAPH, graph=graph)
        await orch.resolve(InvokeRequest(query="q", namespace="ns-mixed"), authorization=TOKEN)
        graph.resolve.assert_awaited_once()
        parts["metric_resolver"].match.assert_awaited_once()

    async def test_a_graph_decline_on_a_mixed_namespace_still_runs_the_sql_steps(self):
        """Only a complete graph call claims a question; a decline falls through."""
        orch, parts = _orchestrator(SQL, GRAPH, graph=_graph(GraphOutcome(declined=DECLINED)))
        await orch.resolve(InvokeRequest(query="q", namespace="ns-mixed"), authorization=TOKEN)
        parts["metric_resolver"].match.assert_awaited_once()
        assert _declined_forwarded(parts) is DECLINED

    async def test_the_sql_decline_wins_over_the_graph_decline_on_a_mixed_namespace(self):
        sql_declined = DeclinedMetricContext(
            metric_id="ad_revenue", metric_name="ad_revenue", sql_template="SUM(x)", unhandled_qualifier="by region"
        )
        orch, parts = _orchestrator(SQL, GRAPH, graph=_graph(GraphOutcome(declined=DECLINED)))
        orch._run_tier1 = AsyncMock(return_value=(None, sql_declined))
        await orch.resolve(InvokeRequest(query="q", namespace="ns-mixed"), authorization=TOKEN)
        assert _declined_forwarded(parts) is sql_declined


class TestWithTheLLMMatcherOn:
    """The LLM matcher answers only what nothing recognised: a graph decline that recognised segments is final."""

    @pytest.mark.parametrize(
        ("outcome", "reaches_the_llm"),
        [(GraphOutcome(declined=DECLINED), False), (GraphOutcome(), True)],
        ids=["recognised-graph-decline", "control-nothing-recognised"],
    )
    async def test_a_recognised_graph_decline_makes_no_model_call_and_goes_on_to_tier2(
        self, outcome: GraphOutcome, reaches_the_llm: bool
    ):
        stub = StubLLM(MatchDecline("stub declined"))
        orch = _fragment_orch()
        orch._llm_fallback = stub  # the matcher itself, so the control sees every call
        orch._graph_tier1 = _graph(outcome)
        orch._sources_registry = _composition(SQL, GRAPH)
        tier2 = orch._structured_query_tier.resolve = AsyncMock(return_value=None)
        await orch.resolve(InvokeRequest(query="how many members adore jazz", namespace="demo"), authorization=TOKEN)
        assert len(stub.calls) == int(reaches_the_llm)
        tier2.assert_awaited_once()
        if not reaches_the_llm:
            assert tier2.await_args.args[2].declined_metric is DECLINED


class TestNotRun:
    async def test_a_sql_only_namespace_never_runs_the_graph_route(self):
        graph = _graph(GraphOutcome(response=ANSWER))
        orch, parts = _orchestrator(SQL, graph=graph)
        await orch.resolve(InvokeRequest(query="q", namespace="ns-sql"), authorization=TOKEN)
        graph.resolve.assert_not_called()
        parts["metric_resolver"].match.assert_awaited_once()

    async def test_an_unknown_composition_never_runs_the_graph_route(self):
        graph = _graph(GraphOutcome(response=ANSWER))
        orch, _ = _orchestrator(graph=graph)
        await orch.resolve(InvokeRequest(query="q", namespace="ns"), authorization=TOKEN)
        graph.resolve.assert_not_called()

    @pytest.mark.parametrize("options", [{"tierOverride": 2}, {"tierOverride": 3}, {"startTier": 2}])
    async def test_a_request_past_tier1_never_runs_the_graph_route(self, options):
        graph = _graph(GraphOutcome(response=ANSWER))
        orch, _ = _orchestrator(GRAPH, graph=graph)
        with contextlib.suppress(NoResultError):  # a pinned Tier 2 with nothing to run reports no result
            await orch.resolve(InvokeRequest(query="q", namespace="ns-graph", options=options), authorization=TOKEN)
        graph.resolve.assert_not_called()


# SQL questions that only mention a graph value or class word.
SQL_QUESTIONS = [
    "What was the total YouTube ad revenue last month?",
    "How many orders above 100 dollars came from the YouTube app?",
    "How many app installs did we have last week?",
    "Which network had the most impressions yesterday?",
    "What is the ad revenue by brand?",
    "What is the ad revenue per genre?",
]


class TestSqlQuestionsOnAMixedNamespace:
    """With graph Tier 1 on, SQL Tier 1 handles these exactly as it does with graph Tier 1 off."""

    @staticmethod
    async def _run(question: str, graph_on: bool) -> tuple[list, object, dict]:
        graph = None
        if graph_on:
            client = structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(Route()))
            labels = GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint()))
            graph = GraphTier1(client, GraphCatalogReader(client), labels)
        orch, parts = _orchestrator(SQL, GRAPH, graph=graph)
        response = await orch.resolve(InvokeRequest(query=question, namespace=NAMESPACE), authorization=TOKEN)
        return parts["metric_resolver"].match.await_args_list, response.result.tier, parts

    @pytest.mark.parametrize("question", SQL_QUESTIONS)
    async def test_sql_tier1_runs_as_with_graph_tier1_off(self, question):
        on_calls, on_tier, on_parts = await self._run(question, graph_on=True)
        off_calls, off_tier, off_parts = await self._run(question, graph_on=False)
        assert on_calls == off_calls and len(on_calls) == 1
        assert on_tier == off_tier
        # The only addition graph Tier 1 may make is graph context for Tier 2 (NL->SQL drops graph blocks).
        on_context, off_context = _declined_forwarded(on_parts), _declined_forwarded(off_parts)
        assert on_context == off_context or (off_context is None and on_context.match_source == GRAPH_MATCH_SOURCE)


class TestEndToEnd:
    @pytest.mark.parametrize("sample", SAMPLES[:6], ids=[s["label"] for s in SAMPLES[:6]])
    async def test_a_typed_sample_on_a_graph_namespace_sends_the_samples_call(self, sample):
        route = Route()
        client = structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(route))
        labels = GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint()))
        orch, parts = _orchestrator(GRAPH, graph=GraphTier1(client, GraphCatalogReader(client), labels))
        response = await orch.resolve(InvokeRequest(query=sample["question"], namespace=NAMESPACE), authorization=TOKEN)
        assert response.result.tier == 1
        assert route.posted() == [sample["request"]]
        parts["metric_resolver"].match.assert_not_called()
        parts["tier2"].resolve.assert_not_called()


@pytest.mark.parametrize("bounded", [False, True])
async def test_member_limit_refusal_reaches_the_caller(bounded):
    import json

    cohort = "households with a YouTube app affinity above 0.8"
    query = ("give me 3 examples of " if bounded else "list ") + cohort
    call = {"segments": SAMPLES[0]["request"]["segments"], "read": "members", "maxMembers": 3 if bounded else 100}
    if not bounded:
        call["entity"] = "household"
    route = Route(answers={json.dumps(call, sort_keys=True): (200, {"status": "refused", "code": "row_limit"})})
    client = structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(route))
    graph = GraphTier1(
        client, GraphCatalogReader(client), GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint()))
    )
    orch, _ = _orchestrator(GRAPH, graph=graph)
    response = await orch.resolve(InvokeRequest(query=query, namespace=NAMESPACE), authorization=TOKEN)
    assert route.posted() == [call]
    assert response.result.metadata["refusal"] == "row_limit"
    assert response.result.result_rows is None and not response.result.partial
