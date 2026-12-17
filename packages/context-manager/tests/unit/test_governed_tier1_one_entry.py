# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed Tier 1 is the one Tier 1 entry: the cascade, the routed Metric plan and the previews all run it first."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.models import InvokeRequest, InvokeResponse
from coa_serve.orchestrator import Orchestrator, TierGating
from coa_serve.response_assembler import ResponseAssembler
from coa_serve.tier1.governed_route import GovernedOutcome, GovernedRefusal
from coa_serve.tier1.graph import GraphOutcome
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

TOKEN = "Bearer example"


def _answer() -> InvokeResponse:
    result = ResponseAssembler().assemble_tier1(
        rows=[{"n": 3}],
        columns=["n"],
        metric_name="orders",
        sql_used="SELECT 3 AS n",
        trace=TraceCollector(),
        namespace="orders",
    )
    return InvokeResponse(result=result)


def _service(outcome: GovernedOutcome) -> tuple[Orchestrator, AsyncMock]:
    governed = MagicMock()
    governed.resolve = AsyncMock(return_value=outcome)
    metric = AsyncMock()
    metric.list_all = MagicMock(return_value=[])
    service = Orchestrator(
        metric_resolver=metric,
        knowledge_retriever=AsyncMock(),
        structured_query_tier=AsyncMock(),
        agentic_retriever=AsyncMock(),
        query_executor=AsyncMock(),
        firewall=MagicMock(),
        governed_tier1=governed,
    )
    service._run_tier1 = AsyncMock(return_value=(None, None))
    service._run_graph_tier1 = AsyncMock(return_value=GraphOutcome())
    return service, governed.resolve


def _request(**options: object) -> InvokeRequest:
    return InvokeRequest(query="how many orders", namespace="orders", options=dict(options))


class TestRoutedMetricPlan:
    async def test_a_governed_answer_is_returned_and_governed_runs_once(self) -> None:
        service, resolve = _service(GovernedOutcome(response=_answer(), recognised=True))
        service._resolve_source_gating = AsyncMock(return_value=TierGating())
        response, _label = await service._single_tier_metric(
            _request(),
            "how many orders",
            TraceCollector(),
            composition=MagicMock(),
            embedding=None,
            model_id=None,
            on_token=None,
            conversation_history=None,
            deadline=None,
            authorization=TOKEN,
        )
        assert response.result.result_rows == [{"n": 3}]
        resolve.assert_awaited_once()
        service._run_tier1.assert_not_awaited()
        service._run_graph_tier1.assert_not_awaited()

    async def test_the_artifact_gates_reach_governed_as_include_sql_and_include_sparql(self) -> None:
        service, resolve = _service(GovernedOutcome(response=_answer(), recognised=True))
        await service._run_tier1_routes(_request(), TierGating(), None, 1, TraceCollector(), None, TOKEN, None)
        kwargs = resolve.await_args.kwargs
        assert set(kwargs) == {"include_sql", "include_sparql"}
        assert "include_debug_info" not in kwargs

    async def test_a_shaped_but_unanswered_question_skips_the_legacy_metric_path_and_keeps_the_refusal(self) -> None:
        refusal = GovernedRefusal("order", "sql", "graph_source_unusable", "no")
        service, _ = _service(GovernedOutcome(recognised=True, refusal=refusal))
        response, declined, definitions, said = await service._run_tier1_routes(
            _request(), TierGating(), None, 1, TraceCollector(), None, TOKEN, None
        )
        assert (response, declined, definitions) == (None, None, None)
        assert said is not None and said["code"] == "graph_source_unusable"
        service._run_tier1.assert_not_awaited()

    async def test_a_question_governed_did_not_shape_goes_on_to_the_legacy_metric_path(self) -> None:
        service, resolve = _service(GovernedOutcome())
        await service._run_tier1_routes(_request(), TierGating(), None, 1, TraceCollector(), None, TOKEN, None)
        resolve.assert_awaited_once()
        service._run_tier1.assert_awaited_once()

    async def test_a_tier_pin_other_than_one_does_not_run_governed(self) -> None:
        service, resolve = _service(GovernedOutcome(response=_answer()))
        await service._run_tier1_routes(_request(), TierGating(), 2, 1, TraceCollector(), None, TOKEN, None)
        resolve.assert_not_awaited()


class TestUnvalidatedAnswerGuard:
    """A governed answer is a metric-engine answer: its rows are not validated, and blocking withholds them."""

    async def test_the_skip_is_recorded_on_the_cascade_and_the_routed_plan(self) -> None:
        service, _ = _service(GovernedOutcome(response=_answer(), recognised=True))
        service._shacl_validator = MagicMock()
        cascade = await service._run_cascade(_request(), authorization=TOKEN)
        routed, *_ = await service._run_tier1_routes(
            _request(), TierGating(), None, 1, TraceCollector(), None, TOKEN, None
        )
        for response in (cascade, routed):
            (step,) = [s for s in response.result.trace if s.step == "shacl_validate"]
            assert step.detail["skipReason"] == "path_not_validated"

    async def test_rows_are_withheld_under_blocking(self) -> None:
        service, _ = _service(GovernedOutcome(response=_answer(), recognised=True))
        service._shacl_validator = MagicMock()
        response = await service._run_cascade(_request(shaclBlocking=True), authorization=TOKEN)
        assert response.result.result_rows == []


class TestCascade:
    async def test_the_cascade_returns_the_governed_answer_through_the_same_entry(self) -> None:
        service, resolve = _service(GovernedOutcome(response=_answer(), recognised=True))
        result = await service._run_cascade(_request(), authorization=TOKEN)
        assert result.result.result_rows == [{"n": 3}]
        resolve.assert_awaited_once()
        service._run_tier1.assert_not_awaited()


class TestPreview:
    async def test_a_preview_runs_governed_first_and_returns_its_compiled_answer(self) -> None:
        service, resolve = _service(GovernedOutcome(response=_answer(), recognised=True))
        response, declined = await service._preview_tier1(
            _request(execute=False), TierGating(), TraceCollector(), TOKEN, None
        )
        assert response is not None and declined is None
        resolve.assert_awaited_once()
        service._run_graph_tier1.assert_not_awaited()

    async def test_a_preview_of_a_shaped_question_does_not_fall_through_to_the_legacy_preview(self) -> None:
        service, _ = _service(GovernedOutcome(recognised=True))
        service._preview_legacy = AsyncMock(return_value=(None, None))
        response, declined = await service._preview_tier1(
            _request(execute=False), TierGating(), TraceCollector(), TOKEN, None
        )
        assert (response, declined) == (None, None)
        service._preview_legacy.assert_not_awaited()
