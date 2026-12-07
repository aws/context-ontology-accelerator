# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""In Tier 1, one deadline governs the whole structured call.

``deadline_s`` is the call's remaining budget when tier1 is entered. It covers binding, compilation and the guard
as well as the execution: a budget spent before submission refuses deadline_exhausted with 0 answer executions and
nothing submitted, the execution gets only what is left, and a budget spent by the time rows come back is a timeout
after the one submission (decoding never starts). The handler's own pre-tier1 deadline_exhausted is metric-service's.
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal

import pytest
from coa_serve.tier1 import metric_evaluate
from coa_serve.tier1.metric_evaluate import answer_to_wire, evaluate_metrics

from .test_metric_evaluate import _firewall, _jazz_request
from .test_metric_read_sql import CATALOG

pytestmark = pytest.mark.unit

_REQUEST = _jazz_request(metrics=["sum_amount"])
_ROW = {"sum_value": Decimal("180.00"), "value_count": 3, "row_count": 4, "fact_count": 4}


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Engine:
    def __init__(self, clock: _Clock | None = None, spend: float = 0.0, sleep: float = 0.0) -> None:
        self.statements: list[str] = []
        self.clock, self.spend, self.sleep = clock, spend, sleep

    async def __call__(self, sql: str) -> list[dict[str, object]]:
        self.statements.append(sql)
        await asyncio.sleep(self.sleep)
        if self.clock is not None:
            self.clock.now += self.spend
        return [dict(_ROW)]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(metric_evaluate, "_clock", fake, raising=False)
    return fake


def _compilation_spends(monkeypatch: pytest.MonkeyPatch, clock: _Clock, seconds: float) -> None:
    compile_read = metric_evaluate.compile_read

    def spending(read, catalog):  # noqa: ANN001, ANN202
        clock.now += seconds
        return compile_read(read, catalog)

    monkeypatch.setattr(metric_evaluate, "compile_read", spending)


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [0.0, -1.0], ids=["zero", "negative"])
async def test_an_exhausted_budget_refuses_deadline_exhausted_with_nothing_submitted(budget: float) -> None:
    engine = _Engine()
    result = await evaluate_metrics(_REQUEST, CATALOG, engine, guard=_firewall, deadline_s=budget)
    assert result.refusal is not None and str(result.refusal.reason) == "deadline_exhausted", result.refusal
    assert result.answer_executions == 0 and engine.statements == []
    assert answer_to_wire(result) == {"status": "refused", "code": "deadline_exhausted", "answerExecutions": 0}


@pytest.mark.asyncio
async def test_compilation_that_spends_the_budget_leaves_no_submission(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    _compilation_spends(monkeypatch, clock, 2.0)
    engine = _Engine()
    result = await evaluate_metrics(_REQUEST, CATALOG, engine, guard=_firewall, deadline_s=1.0)
    assert result.refusal is not None and str(result.refusal.reason) == "deadline_exhausted", result.refusal
    assert result.answer_executions == 0 and engine.statements == []


@pytest.mark.asyncio
async def test_the_execution_gets_only_the_budget_compilation_left(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    _compilation_spends(monkeypatch, clock, 0.8)
    engine = _Engine(sleep=0.5)  # fits the 1.0 s budget, not the 0.2 s left
    result = await evaluate_metrics(_REQUEST, CATALOG, engine, guard=_firewall, deadline_s=1.0)
    assert result.refusal is not None and str(result.refusal.reason) == "timeout", result.refusal
    assert result.answer_executions == 1 and engine.statements == [result.sql]


@pytest.mark.asyncio
async def test_a_budget_spent_by_the_time_rows_return_is_a_timeout_before_decoding(clock: _Clock) -> None:
    engine = _Engine(clock=clock, spend=5.0)
    result = await evaluate_metrics(_REQUEST, CATALOG, engine, guard=_firewall, deadline_s=1.0)
    assert result.refusal is not None and str(result.refusal.reason) == "timeout", result.refusal
    assert result.answer is None and result.answer_executions == 1 and engine.statements == [result.sql]


@pytest.mark.asyncio
async def test_a_budget_that_lasts_answers(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    _compilation_spends(monkeypatch, clock, 0.2)
    engine = _Engine(clock=clock, spend=0.3)
    result = await evaluate_metrics(_REQUEST, CATALOG, engine, guard=_firewall, deadline_s=1.0)
    assert result.refusal is None and result.answer is not None and str(result.answer.value) == "180.00"
    assert result.answer_executions == 1 and engine.statements == [result.sql]


# The boundaries and the clock are pinned; the late-rows timeout
# reports its cancellation like every other timeout.


@pytest.mark.asyncio
async def test_exactly_no_budget_left_is_deadline_exhausted_on_a_frozen_clock(clock: _Clock) -> None:
    engine = _Engine()
    result = await evaluate_metrics(_REQUEST, CATALOG, engine, guard=_firewall, deadline_s=0.0)
    assert result.refusal is not None and str(result.refusal.reason) == "deadline_exhausted", result.refusal
    assert result.answer_executions == 0 and engine.statements == []


def test_the_deadline_is_read_on_the_monotonic_clock() -> None:
    assert metric_evaluate._clock is time.monotonic


@pytest.mark.asyncio
async def test_rows_back_exactly_at_the_deadline_are_late(clock: _Clock) -> None:
    engine = _Engine(clock=clock, spend=1.0)
    result = await evaluate_metrics(_REQUEST, CATALOG, engine, guard=_firewall, deadline_s=1.0)
    assert result.refusal is not None and str(result.refusal.reason) == "timeout", result.refusal
    assert result.answer is None and result.answer_executions == 1


@pytest.mark.asyncio
async def test_the_late_rows_timeout_reports_its_cancellation_as_unproven(clock: _Clock) -> None:
    engine = _Engine(clock=clock, spend=5.0)
    result = await evaluate_metrics(_REQUEST, CATALOG, engine, guard=_firewall, deadline_s=1.0)
    wire = answer_to_wire(result)
    assert wire == {"status": "refused", "code": "timeout", "answerExecutions": 1, "remoteCancellation": "unproven"}
