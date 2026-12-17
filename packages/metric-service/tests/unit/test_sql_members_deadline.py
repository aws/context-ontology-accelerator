# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At the handler, for members reads: compilation is charged.

One deadline covers the whole request. A members read whose compilation spends the budget is ``deadline_exhausted``
with nothing submitted; otherwise the one statement runs within what is left after compilation. The clock is a fake
monotonic one, advanced by the compiler.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import sql_members

from .test_evaluate_metrics_boundaries import _sql_catalog
from .test_evaluate_metrics_sql_members import _call, _handle
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


def _bare(body: dict[str, Any]) -> dict[str, Any]:
    """A refusal without its ``message`` (every refusal says why; these tests pin the code and the counters)."""
    return {k: v for k, v in body.items() if k != "message"}


YOUTUBE = [("app", "youtube", "0.5", False)]
LAKESIDE = [{"dimension": "housemates.dma", "operator": "equals", "values": ["Lakeside"]}]


class _Clock:
    """Starts at the real monotonic time: Deadline's start is read with the real clock (its default_factory)."""

    def __init__(self) -> None:
        self.now = time.monotonic()

    def __call__(self) -> float:
        return self.now


def _slow(clock: _Clock, spent: float, compile_fn: Any) -> Any:
    def compiled(*args: Any, **kwargs: Any) -> Any:
        clock.now += spent
        return compile_fn(*args, **kwargs)

    return compiled


@pytest.mark.parametrize(("name", "extra"), [("compose", {}), ("compile_members", {"filters": LAKESIDE})])
def test_a_compilation_that_spends_the_budget_submits_nothing(name: str, extra: dict[str, Any]) -> None:
    _sql_catalog(dma_filterable=True)
    clock = _Clock()
    with (
        patch("coa_serve.deadline.time.monotonic", clock),
        patch.object(sql_members, name, _slow(clock, 2.0, getattr(sql_members, name))),
    ):
        body, executor = _handle({**_call(YOUTUBE, maxMembers=40, timeoutMs=1000), **extra})
    assert (_bare(body), executor.statements) == (
        {"status": "refused", "code": "deadline_exhausted", "answerExecutions": 0},
        [],
    )


def test_with_budget_left_after_compilation_the_read_runs_once() -> None:
    _sql_catalog()
    clock = _Clock()
    with (
        patch("coa_serve.deadline.time.monotonic", clock),
        patch.object(sql_members, "compose", _slow(clock, 0.1, sql_members.compose)),
    ):
        body, executor = _handle(_call(YOUTUBE, maxMembers=40, timeoutMs=1000))
    assert (body["status"], body["answerExecutions"], len(executor.statements)) == ("ok", 1, 1), body
