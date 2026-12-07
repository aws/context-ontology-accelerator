# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""On graph, one deadline governs the whole structured request.

execute_measure takes budget_seconds, the time the handler has left. It fixes one monotonic deadline on entry. If
the deadline has passed by the time the read would be submitted, the read refuses deadline_exhausted at
execution with 0 submissions. Otherwise the remaining budget bounds the engine, along with the source's
timeout_seconds, on every read route. No budget means the source timeout alone, as before.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from measure_support import interest, write_fixture

from coa_metric_graph import measure_runtime
from coa_metric_graph.measure_models import MeasureCompiled, MeasureRows
from coa_metric_graph.measure_operation import real_measure_operation

READS = {"sum": {"metrics": ["sum_amount"]}, "count": {"metrics": ["member_count"]},
         "members": {"read": "members", "maxMembers": 10}}  # fmt: skip
EXHAUSTED = ("refused", "execution", "deadline_exhausted")


def request(read: str) -> dict[str, object]:
    return {"segments": [interest()], **READS[read]}


def outcome(result: dict[str, object]) -> tuple[object, ...]:
    return result["status"], result.get("stage"), result.get("code")


@pytest.mark.parametrize("read", sorted(READS))
@pytest.mark.parametrize("budget", [0, -1.0])
def test_a_spent_budget_is_deadline_exhausted_with_no_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str, budget: float
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    result = measure_runtime.execute_measure(*write_fixture(tmp_path), request(read), budget_seconds=budget)
    assert (outcome(result), calls) == (EXHAUSTED, [])


class Clock:
    """A monotonic clock that moves only when the test moves it."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def compiling_for(monkeypatch: pytest.MonkeyPatch, clock: Clock, seconds: float) -> None:
    """Compilation takes ``seconds`` on ``clock``."""
    compile_measure = measure_runtime.compile_measure

    def timed(*args: object, **kwargs: object) -> object:
        clock.now += seconds
        return compile_measure(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(measure_runtime, "compile_measure", timed)


def test_compilation_spends_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    compiling_for(monkeypatch, clock, 0.3)
    result = measure_runtime.execute_measure(*write_fixture(tmp_path), request("sum"), budget_seconds=0.1, clock=clock)
    assert outcome(result) == EXHAUSTED


def test_the_remaining_budget_bounds_the_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock, bounds = Clock(), []
    compiling_for(monkeypatch, clock, 0.25)
    run = measure_runtime.deadline_measure_rows

    def bounded(compiled: MeasureCompiled, operation: measure_runtime.MeasureOperation) -> MeasureRows:
        bounds.append(compiled.source.timeout_seconds)
        return run(compiled, operation)

    def slow(dataset: str, query: str) -> MeasureRows:
        time.sleep(3)
        return real_measure_operation(dataset, query)

    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", bounded)
    paths = write_fixture(tmp_path)
    result = measure_runtime.execute_measure(*paths, request("sum"), operation=slow, budget_seconds=0.5, clock=clock)
    assert (outcome(result), bounds) == (("refused", "execution", "timeout"), [0.25]), result


@pytest.mark.parametrize("read", sorted(READS))
def test_an_ample_budget_answers(tmp_path: Path, read: str) -> None:
    result = measure_runtime.execute_measure(*write_fixture(tmp_path), request(read), budget_seconds=30)
    assert result["status"] == "ok", result
