# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deep reasoning's time budget stops within the request's deadline.

After Tier 1 and Tier 2 have spent part of a request, deep reasoning's configured budget alone could outlast the
request's timeout, ending the request with no answer. ``within_deadline`` cuts the session's budget to the time left.
"""

from __future__ import annotations

import pytest
from coa_serve.deadline import Deadline
from coa_serve.tier3.agentic.budget import DEADLINE_MARGIN_S, AgenticBudgetConfig, within_deadline
from coa_serve.trace import TraceCollector

from .test_orchestrator_routing import _build, _request

pytestmark = pytest.mark.unit

CONFIG = AgenticBudgetConfig(time_budget_s=145.0)


def test_no_deadline_keeps_the_configured_budget() -> None:
    assert within_deadline(CONFIG, None) is CONFIG


def test_a_request_with_less_time_left_cuts_the_budget_to_it() -> None:
    cut = within_deadline(CONFIG, Deadline(budget_s=60.0))
    assert cut.time_budget_s == pytest.approx(60.0 - DEADLINE_MARGIN_S, abs=0.5)
    assert cut.max_steps == CONFIG.max_steps and cut.synthesis_reserve_s == CONFIG.synthesis_reserve_s


def test_a_request_with_more_time_left_never_grows_the_budget() -> None:
    assert within_deadline(CONFIG, Deadline(budget_s=300.0)) is CONFIG


def test_an_almost_spent_request_still_gets_a_positive_budget() -> None:
    assert within_deadline(CONFIG, Deadline(budget_s=2.0)).time_budget_s == 1.0


@pytest.mark.asyncio
async def test_the_routed_deep_reasoning_path_receives_the_request_deadline() -> None:
    env = _build(verdict='{"tiers": ["knowledge"], "operation": "causal"}')
    deadline = Deadline(budget_s=120.0)
    await env.orch.resolve(_request("why did revenue drop?"), deadline=deadline)
    env.agentic.resolve.assert_awaited_once()
    assert env.agentic.resolve.await_args.kwargs["deadline"] is deadline


class _Stop(Exception):
    """Raised by the captured clock: the test needs only the budget the session starts with."""


@pytest.mark.parametrize(("deadline_s", "expected_s"), [(20.0, 15.0), (None, 145.0)])
async def test_the_retriever_starts_its_session_clock_on_the_cut_budget(
    monkeypatch: pytest.MonkeyPatch, deadline_s: float | None, expected_s: float
) -> None:
    from unittest.mock import MagicMock

    from coa_serve.tier3.agentic import retriever as retriever_mod

    seen: list[AgenticBudgetConfig] = []

    def capture(config: AgenticBudgetConfig, **_: object) -> None:
        seen.append(config)
        raise _Stop

    monkeypatch.setattr(retriever_mod, "BudgetClock", capture)
    agentic = retriever_mod.AgenticRetriever(MagicMock(), MagicMock(), MagicMock(), MagicMock(), CONFIG)
    deadline = Deadline(budget_s=deadline_s) if deadline_s is not None else None
    with pytest.raises(_Stop):
        await agentic.resolve("why did revenue drop?", "ns-a", deadline=deadline)
    (config,) = seen
    assert config.time_budget_s == pytest.approx(expected_s, abs=0.5)


async def test_a_path_that_threads_no_deadline_uses_the_request_s() -> None:
    from coa_serve import orchestrator as orchestrator_mod

    env = _build(verdict='{"tiers": ["knowledge"], "operation": "causal"}')
    deadline = Deadline(budget_s=90.0)
    token = orchestrator_mod._REQUEST_DEADLINE.set(deadline)
    try:
        await env.orch._run_tier3("why did revenue drop?", "ns-a", TraceCollector(), force_deep_reasoning=True)
    finally:
        orchestrator_mod._REQUEST_DEADLINE.reset(token)
    env.agentic.resolve.assert_awaited_once()
    assert env.agentic.resolve.await_args.kwargs["deadline"] is deadline


async def test_a_request_s_deadline_does_not_leak_into_the_next_request() -> None:
    from coa_serve import orchestrator as orchestrator_mod

    env = _build(verdict='{"tiers": ["knowledge"], "operation": "causal"}')
    await env.orch.resolve(_request("why did revenue drop?"), deadline=Deadline(budget_s=0.0))
    assert orchestrator_mod._REQUEST_DEADLINE.get() is None
    await env.orch.resolve(_request("why did revenue drop?"))
    assert env.agentic.resolve.await_args.kwargs["deadline"] is None


async def test_the_deadline_is_reset_when_the_request_raises() -> None:
    from coa_serve import orchestrator as orchestrator_mod

    env = _build(verdict='{"tiers": ["knowledge"], "operation": "causal"}')
    env.agentic.resolve.side_effect = RuntimeError("boom")
    with pytest.raises(Exception):  # noqa: B017 - whatever the error, the deadline must not outlive the request
        await env.orch.resolve(_request("why did revenue drop?"), deadline=Deadline(budget_s=60.0))
    assert orchestrator_mod._REQUEST_DEADLINE.get() is None
