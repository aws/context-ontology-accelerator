# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Stored-term checks and rewrites reserve time for execution inside the request deadline."""

from __future__ import annotations

import asyncio
import re
from unittest.mock import AsyncMock

import pytest
from coa_serve.deadline import Deadline
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector

from .sparql_fakes import platform_neptune  # noqa: F401 - pytest fixture
from .test_sparql_stored_terms import _CHILD_QUERY, _GENRE, _HAS, _PARENT_QUERY, _strategy, _translation

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("platform_neptune")]


class _FrozenDeadline(Deadline):
    """A deadline whose clock does not move, so a loaded runner cannot spend the budget before the strategy runs."""

    def elapsed_s(self) -> float:
        return 0.0


def _context(budget_s: float) -> StrategyContext:
    return StrategyContext(
        embedding=None, options={}, trace=TraceCollector(), deadline=_FrozenDeadline(budget_s), profile={}
    )


async def _outlast_the_budget() -> None:
    """Outlasts the deadline but not the strategy's fixed caps (2 s, 10 s), so only the deadline cancels it in time.

    The slow tests run with a 1 s budget: the checks before the slow step must still finish within it on a
    loaded CI runner, where they take several times longer than locally.
    """
    await asyncio.sleep(1.6)


async def test_slow_presence_checks_are_cancelled_and_the_original_query_still_runs() -> None:
    strategy, translator, client = _strategy([_translation(_PARENT_QUERY)], {})
    cancelled = []

    async def slow_ask(sparql: str) -> bool:
        try:
            await _outlast_the_budget()
            return True
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    client.ask = AsyncMock(side_effect=slow_ask)
    result = await strategy.resolve("households", "ns", _context(1.0))
    assert result is not None
    assert cancelled
    assert cancelled == [True] * client.ask.await_count
    assert translator.translate.await_count == 1
    client.query.assert_awaited_once()


async def test_nearly_spent_deadline_skips_presence_checks() -> None:
    strategy, translator, client = _strategy([_translation(_PARENT_QUERY)], {})
    assert await strategy.resolve("households", "ns", _context(0.05)) is not None
    client.ask.assert_not_awaited()
    assert translator.translate.await_count == 1


async def test_presence_check_server_deadline_fits_the_remaining_optional_work() -> None:
    strategy, _, client = _strategy([_translation(_PARENT_QUERY)], {_HAS: True})
    assert await strategy.resolve("households", "ns", _context(0.3)) is not None
    for call in client.ask.await_args_list:
        timeout = re.search(r"queryTimeout>\s+(\d+)", call.args[0])
        assert timeout is not None
        assert 1 <= int(timeout[1]) <= 200


async def test_slow_rewrite_is_cancelled_and_a_known_unstored_query_is_not_executed() -> None:
    strategy, translator, client = _strategy([], {_HAS: False, _GENRE: True})
    cancelled = []
    calls = []

    async def translate(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            return _translation(_PARENT_QUERY)
        try:
            await _outlast_the_budget()
            return _translation(_CHILD_QUERY)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    translator.translate = AsyncMock(side_effect=translate)
    assert await strategy.resolve("households", "ns", _context(1.0)) is None
    assert cancelled == [True]
    client.query.assert_not_awaited()
