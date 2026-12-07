# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Characterization of SQL Tier 1 timeout behavior: what a caller sees, and whether Tier 2 runs.

Pins the behavior as it is today, so a new Tier 1 producer can be held to the same contract:

- the answer query times out in the executor: terminal ``DataSourceUnavailableError`` (502),
  no Tier 2 or Tier 3;
- the request deadline is already exhausted, or runs out during Tier 1, before the answer
  query: the query is skipped (trace ``t1.execute`` ``skipped``) and the request falls
  through to Tier 2, or ``NoResultError`` (404) when Tier 1 is pinned;
- the outer resolve timeout in the blocking handler: ``TimeoutError`` (504), including when it
  fires while the Tier 1 answer query is still running (the cancellation is not converted
  into a 502);
- because every deadline starts at 1 s or more and the skip check is ``< 1``, a caller
  ``timeoutMs`` of 1000 or less means Tier 1 never runs its answer query.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import coa_serve.main as main_mod
import pytest
from coa_serve.clients.athena import AthenaTimeoutError
from coa_serve.clients.base import QueryResult
from coa_serve.deadline import Deadline
from coa_serve.exceptions import DataSourceUnavailableError, NoResultError
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import Orchestrator
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier2.strategy import StrategyOption, StrategyResult, StructuredQueryTier
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

_QUESTION = "What is revenue?"
_FAILED = "Metric 'revenue' execution failed: {}"


def _orchestrator() -> tuple[Orchestrator, dict]:
    metric_resolver = AsyncMock()
    metric_resolver.list_all = MagicMock(return_value=[])
    metric_resolver.match.return_value = MetricMatch(
        found=True,
        metric_name="revenue",
        sql_template="SELECT sum(amount) FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    query_executor = AsyncMock()
    query_executor.execute.return_value = QueryResult(
        rows=[{"total": 42000}], columns=["total"], row_count=1, truncated=False
    )
    strategy = MagicMock()
    strategy.name = StrategyOption.ONTOP
    strategy.resolve = AsyncMock(
        return_value=StrategyResult(
            sql="SELECT id FROM claims",
            rows=[{"id": "1"}],
            columns=["id"],
            confidence=0.85,
            strategy_name=StrategyOption.ONTOP,
            trace_steps=[],
            ontop_assembly=True,
            sparql="SELECT ?x WHERE { ?x a :Claim }",
            row_count=1,
            truncated=False,
            retrieved_tables=[],
            expanded_tables=[],
            ontology_version="2026-09-12T08:15:00Z",
        )
    )
    knowledge_retriever = AsyncMock()
    knowledge_retriever.lexical_enabled = False
    orch = Orchestrator(
        metric_resolver=metric_resolver,
        knowledge_retriever=knowledge_retriever,
        structured_query_tier=StructuredQueryTier(strategies=[strategy]),
        query_executor=query_executor,
    )
    return orch, {"executor": query_executor, "tier2": strategy.resolve, "tier3": knowledge_retriever.resolve}


def _step(trace: TraceCollector, name: str):
    return next(s for s in trace.steps if s.step == name)


def _deadline(remaining: float) -> MagicMock:
    deadline = MagicMock()
    deadline.remaining_s.return_value = remaining
    return deadline


# --- executor timeout: terminal 502 ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [AthenaTimeoutError("Athena query q-1 timed out after 35s"), TimeoutError()])
@pytest.mark.parametrize("options", [{}, {"tierOverride": 1}])
async def test_executor_timeout_is_terminal_data_source_unavailable(timeout: Exception, options: dict) -> None:
    orch, parts = _orchestrator()
    parts["executor"].execute.side_effect = timeout
    trace = TraceCollector()

    with pytest.raises(DataSourceUnavailableError) as raised:
        await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo", options=options), trace=trace)

    error = raised.value
    assert error.status_code == 502
    assert error.error_type == "DataSourceUnavailableError"
    assert error.message == _FAILED.format(type(timeout).__name__)
    assert error.__cause__ is timeout
    assert error.to_dict("req-1") == {
        "error": "DataSourceUnavailableError",
        "message": _FAILED.format(type(timeout).__name__),
        "requestId": "req-1",
        "statusCode": 502,
    }
    parts["tier2"].assert_not_awaited()
    parts["tier3"].assert_not_awaited()
    executed = _step(trace, "t1.execute")
    assert executed.status == "error"
    assert executed.detail["error"] == type(timeout).__name__
    assert executed.detail["timeoutSeconds"] == 35


@pytest.mark.asyncio
async def test_timeout_clamped_to_the_deadline_then_hit_is_still_terminal() -> None:
    orch, parts = _orchestrator()
    parts["executor"].execute.side_effect = AthenaTimeoutError("timed out after 2s")
    trace = TraceCollector()

    with pytest.raises(DataSourceUnavailableError):
        await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo"), trace=trace, deadline=_deadline(2.5))

    assert parts["executor"].execute.call_args.kwargs["timeout_seconds"] == 2
    assert _step(trace, "t1.execute").detail["timeoutSeconds"] == 2
    parts["tier2"].assert_not_awaited()


# --- deadline exhausted before Tier 1 executes: skip and fall through --------------


@pytest.mark.asyncio
async def test_deadline_exhausted_before_tier1_skips_the_query_and_falls_through_to_tier2() -> None:
    orch, parts = _orchestrator()
    deadline = _deadline(0.0)
    trace = TraceCollector()

    response = await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo"), trace=trace, deadline=deadline)

    assert response.result.tier == 2
    orch._metric_resolver.match.assert_awaited_once()  # the deadline is not consulted before matching
    deadline.remaining_s.assert_called_once_with()  # only at the answer query
    parts["executor"].execute.assert_not_awaited()
    parts["tier2"].assert_awaited_once()
    skipped = _step(trace, "t1.execute")
    assert skipped.status == "skipped"
    assert skipped.detail == {"reason": "request deadline exhausted", "remainingSeconds": 0.0}


@pytest.mark.asyncio
async def test_deadline_exhausted_with_tier1_pinned_is_no_result() -> None:
    orch, parts = _orchestrator()

    with pytest.raises(NoResultError) as raised:
        await orch.resolve(
            InvokeRequest(query=_QUESTION, namespace="demo", options={"tierOverride": 1}), deadline=_deadline(0.0)
        )

    assert raised.value.status_code == 404
    assert raised.value.tier == 1
    assert raised.value.to_dict("req-1") == {
        "error": "NoResultError",
        "message": "No result for the requested tier (tierOverride=1)",
        "requestId": "req-1",
        "statusCode": 404,
    }
    parts["executor"].execute.assert_not_awaited()
    parts["tier2"].assert_not_awaited()


# --- deadline runs out during Tier 1: same skip and fall-through ------------------


@pytest.mark.asyncio
async def test_deadline_running_out_during_tier1_skips_the_query_and_falls_through() -> None:
    orch, parts = _orchestrator()
    match = orch._metric_resolver.match.return_value

    async def slow_match(*_args, **_kwargs):
        await asyncio.sleep(0.2)
        return match

    orch._metric_resolver.match.side_effect = slow_match
    trace = TraceCollector()

    response = await orch.resolve(
        InvokeRequest(query=_QUESTION, namespace="demo"), trace=trace, deadline=Deadline(budget_s=1.0)
    )

    assert response.result.tier == 2
    parts["executor"].execute.assert_not_awaited()
    skipped = _step(trace, "t1.execute")
    assert skipped.status == "skipped"
    assert skipped.detail["reason"] == "request deadline exhausted"
    assert 0 < skipped.detail["remainingSeconds"] < 1


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_ms", [1, 500, 1000])
async def test_a_caller_timeout_of_one_second_or_less_never_runs_the_tier1_query(timeout_ms: int) -> None:
    # Deadline.from_budget floors every budget at 1 s; any elapsed time then reads below 1.
    orch, parts = _orchestrator()
    request = InvokeRequest(query=_QUESTION, namespace="demo", options={"timeoutMs": timeout_ms})

    response = await orch.resolve(request, deadline=main_mod._build_deadline(request))

    assert response.result.tier == 2
    parts["executor"].execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [0.999, 1.0])
async def test_the_skip_threshold_is_one_second(remaining: float) -> None:
    orch, parts = _orchestrator()
    trace = TraceCollector()

    await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo"), trace=trace, deadline=_deadline(remaining))

    if remaining < 1:
        parts["executor"].execute.assert_not_awaited()
        assert _step(trace, "t1.execute").detail == {"reason": "request deadline exhausted", "remainingSeconds": 0.999}
    else:
        assert parts["executor"].execute.call_args.kwargs["timeout_seconds"] == 1


# --- the blocking handler: HTTP status and fields ---------------------------------


async def _blocking(monkeypatch: pytest.MonkeyPatch, orchestrator) -> list[dict]:
    monkeypatch.setattr(main_mod, "_orchestrator", orchestrator)
    request = InvokeRequest(query=_QUESTION, namespace="demo")
    return [event async for event in main_mod._handle_blocking_query(request, "req-1")]


@pytest.mark.asyncio
async def test_blocking_handler_returns_the_executor_timeout_as_502(monkeypatch: pytest.MonkeyPatch) -> None:
    orch, parts = _orchestrator()
    parts["executor"].execute.side_effect = AthenaTimeoutError("timed out")

    (event,) = await _blocking(monkeypatch, orch)

    assert set(event) == {"error", "message", "requestId", "statusCode", "metadata"}
    assert event["error"] == "DataSourceUnavailableError"
    assert event["message"] == _FAILED.format("AthenaTimeoutError")
    assert event["requestId"] == "req-1"
    assert event["statusCode"] == 502
    assert isinstance(event["metadata"]["totalMs"], int)


@pytest.mark.asyncio
async def test_blocking_handler_outer_resolve_timeout_is_504(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never_finishes(*_args, **_kwargs):
        await asyncio.sleep(10)

    stuck = MagicMock()
    stuck.resolve = never_finishes
    monkeypatch.setattr(main_mod, "RESOLVE_TIMEOUT_S", 0.05)

    (event,) = await _blocking(monkeypatch, stuck)

    assert set(event) == {"error", "message", "requestId", "statusCode", "metadata"}
    assert event["error"] == "TimeoutError"
    assert event["message"] == "Query resolution timed out"
    assert event["statusCode"] == 504
    assert isinstance(event["metadata"]["totalMs"], int)


@pytest.mark.asyncio
async def test_outer_timeout_while_the_tier1_query_runs_is_504_not_502(monkeypatch: pytest.MonkeyPatch) -> None:
    # The query starts (1.5 s budget leaves >= 1 s at the check, so it gets timeout 1) and
    # hangs; the outer wait_for cancels it. Tier 1's `except Exception` does not catch the
    # cancellation, so the caller gets the transport 504, not a DataSourceUnavailableError.
    orch, parts = _orchestrator()
    started = asyncio.Event()

    async def hangs(*_args, **_kwargs):
        started.set()
        await asyncio.sleep(10)

    parts["executor"].execute.side_effect = hangs
    monkeypatch.setattr(main_mod, "RESOLVE_TIMEOUT_S", 1.5)

    (event,) = await _blocking(monkeypatch, orch)

    assert started.is_set()
    assert parts["executor"].execute.call_args.kwargs["timeout_seconds"] == 1
    assert event["error"] == "TimeoutError"
    assert event["statusCode"] == 504
    parts["tier2"].assert_not_awaited()
