# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The fragment (composed-metric) route of Tier 1 follows the same timeout contract as SQL Tier 1.

Mirrors ``test_tier1_timeout_contract.py`` row by row for a question the fragment path answers:

- the composed query times out in the executor: terminal ``DataSourceUnavailableError`` (502);
- the request deadline is read once, just before the composed query: under 1 s left skips the
  query and falls through to Tier 2 (``NoResultError`` 404 when Tier 1 is pinned), otherwise
  the executor timeout is clamped to the whole seconds left. Fragment matching itself is not
  cut short by the deadline;
- the outer resolve timeout in the blocking handler: ``TimeoutError`` (504), also while the
  composed query is running.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import MagicMock, patch

import coa_serve.main as main_mod
import pytest
from coa_serve import orchestrator as orchestrator_module
from coa_serve.clients.athena import AthenaTimeoutError
from coa_serve.clients.base import QueryResult
from coa_serve.deadline import Deadline
from coa_serve.exceptions import DataSourceUnavailableError, NoResultError
from coa_serve.models import InvokeRequest
from coa_serve.tier1 import fragment_serve, lexicon
from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier1.value_index import StaticValueProvider
from coa_serve.tier1.values import MappingValueResolver
from coa_serve.trace import TraceCollector

from tests.unit.test_orchestrator import _make_orchestrator
from tests.unit.test_orchestrator_fragment import _DEF

pytestmark = pytest.mark.unit

_QUESTION = "how many members listen to jazz"
_FAILED = "Metric 'listens_to' execution failed: {}"


_VALUES = {"jazz": "genre", "us": "country"}


class _ReplayMatcher:
    """The real spaCy matcher's answer to _QUESTION, recorded once and replayed.

    Every test here is about the executor timeout and the deadline, not how fast a host matches: on a
    loaded host the real match outlasted _FRAGMENT_RESOLVE_BUDGET_S and the path declined.
    """

    shaped: Any = None

    async def match(self, *_args: Any, **_kwargs: Any) -> Any:
        return self.shaped


_REPLAY = _ReplayMatcher()


@pytest.fixture(autouse=True, scope="module")
def _record_match() -> None:
    # Awaited once, outside every test's bound (the earlier warm-up built the coroutine and never ran it).
    _REPLAY.shaped = asyncio.run(
        fragment_serve.get_matcher().match(_QUESTION, [_DEF], MappingValueResolver(_VALUES), lexicon.DEFAULT_LANGUAGE)
    )
    assert not isinstance(_REPLAY.shaped, MatchDecline), _REPLAY.shaped


def _orchestrator():
    """An orchestrator whose fragment path answers _QUESTION, built like the fragment-route tests."""
    orch, parts = _make_orchestrator(metric_found=False, return_parts=True)
    orch._metric_resolver.fragment_definitions = MagicMock(return_value=[_DEF])
    orch._metric_resolver.exact_name_synonym_match = MagicMock(return_value=MetricMatch(found=False))
    orch._metric_resolver.is_fragment = MagicMock(return_value=False)
    orch._metric_resolver.list_all = MagicMock(return_value=[])
    orch._value_provider = StaticValueProvider(MappingValueResolver(_VALUES))
    orch._fragment_matcher = _REPLAY
    orch._query_executor.execute.return_value = QueryResult(
        rows=[{"n": 7}], columns=["n"], row_count=1, truncated=False
    )
    orch.tier2 = parts["strategy_resolve"]
    return orch


def _tier2(orch):
    return orch.tier2


def _step(trace: TraceCollector, name: str, status: str | None = None):
    return next(s for s in trace.steps if s.step == name and (status is None or s.status == status))


def _deadline(remaining: float) -> MagicMock:
    deadline = MagicMock()
    deadline.remaining_s.return_value = remaining
    return deadline


class _SlowValues:
    """A value provider whose cold lookup takes ``delay_s`` (the fragment path's matching cost)."""

    def __init__(self, delay_s: float) -> None:
        self._delay_s = delay_s

    async def resolver_for(self, *_args):
        await asyncio.sleep(self._delay_s)
        return MappingValueResolver({"jazz": "genre", "us": "country"})


@pytest.mark.asyncio
async def test_the_contract_holds_on_a_host_where_matching_outlasts_the_fragment_bound() -> None:
    # A loaded host (load ~79, in a context-manager unit run) took longer than _FRAGMENT_RESOLVE_BUDGET_S to match, so
    # the path declined and these tests got tier 2. Scaled down: matching 0.6 s against a 0.3 s bound. The tests
    # are about the executor timeout and the deadline, so matching speed must not change them.
    spacy_matcher = type(fragment_serve.get_matcher())
    real_match = spacy_matcher.match

    async def slow_match(self, *args, **kwargs):
        await asyncio.sleep(0.6)
        return await real_match(self, *args, **kwargs)

    orch = _orchestrator()
    with (
        patch.object(orchestrator_module, "_FRAGMENT_RESOLVE_BUDGET_S", 0.3),
        patch.object(spacy_matcher, "match", slow_match),
    ):
        response = await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo"))
    assert response.result.tier == 1


class _DelayedReplay:
    """The recorded match, answered after ``delay_s``: a matcher whose work does or does not fit the bound."""

    def __init__(self, delay_s: float) -> None:
        self._delay_s = delay_s

    async def match(self, *_args: Any, **_kwargs: Any) -> Any:
        await asyncio.sleep(self._delay_s)
        return _REPLAY.shaped


@pytest.mark.asyncio
@pytest.mark.parametrize(("delay_s", "tier"), [(0.0, 1), (10.0, 2)])
async def test_the_fragment_bound_cuts_matching_that_outlasts_it(delay_s: float, tier: int) -> None:
    # A2-1 (its probe, adopted): a match inside the 0.3 s bound answers at tier 1; one that
    # takes 10 s is cut at the bound (the fragment_timeout step) and falls through well before it would finish, with
    # room for a loaded runner.
    orch = _orchestrator()
    orch._fragment_matcher = _DelayedReplay(delay_s)
    trace = TraceCollector()
    with patch.object(orchestrator_module, "_FRAGMENT_RESOLVE_BUDGET_S", 0.3):
        started = time.perf_counter()
        response = await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo"), trace=trace)
        elapsed = time.perf_counter() - started
    assert response.result.tier == tier
    timed_out = [s for s in trace.steps if s.status == "fragment_timeout"]
    assert bool(timed_out) == (tier == 2)
    if tier == 2:
        assert elapsed < 5.0, elapsed


@pytest.mark.asyncio
async def test_the_fragment_path_answers_this_question() -> None:
    # Precondition for every test below: the composed query, not the legacy match, is what runs.
    orch = _orchestrator()
    response = await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo"))
    assert response.result.tier == 1
    orch._metric_resolver.match.assert_not_called()


# --- executor timeout on the composed query: terminal 502 --------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [AthenaTimeoutError("Athena query q-1 timed out after 35s"), TimeoutError()])
@pytest.mark.parametrize("options", [{}, {"tierOverride": 1}])
async def test_fragment_executor_timeout_is_terminal_data_source_unavailable(timeout: Exception, options: dict) -> None:
    orch = _orchestrator()
    orch._query_executor.execute.side_effect = timeout
    trace = TraceCollector()

    with pytest.raises(DataSourceUnavailableError) as raised:
        await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo", options=options), trace=trace)

    error = raised.value
    assert error.status_code == 502
    assert error.message == _FAILED.format(type(timeout).__name__)
    assert error.__cause__ is timeout
    orch._metric_resolver.match.assert_not_called()  # no fall-through to the legacy match
    _tier2(orch).assert_not_awaited()
    executed = _step(trace, "t1.execute")
    assert executed.status == "error"
    assert executed.detail["timeoutSeconds"] == 35


@pytest.mark.asyncio
async def test_fragment_timeout_clamped_to_the_deadline_then_hit_is_still_terminal() -> None:
    orch = _orchestrator()
    orch._query_executor.execute.side_effect = AthenaTimeoutError("timed out after 2s")

    with pytest.raises(DataSourceUnavailableError):
        await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo"), deadline=_deadline(2.5))

    assert orch._query_executor.execute.call_args.kwargs["timeout_seconds"] == 2
    _tier2(orch).assert_not_awaited()


# --- the deadline is read once, just before the composed query ---------------------


@pytest.mark.asyncio
async def test_fragment_path_reads_the_deadline_once_just_before_the_query() -> None:
    orch = _orchestrator()
    deadline = _deadline(10.0)

    response = await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo"), deadline=deadline)

    assert response.result.tier == 1
    deadline.remaining_s.assert_called_once_with()
    assert orch._query_executor.execute.call_args.kwargs["timeout_seconds"] == 10


@pytest.mark.asyncio
async def test_slow_fragment_matching_is_not_cut_short_while_the_deadline_still_leaves_a_second() -> None:
    # Matching takes 1.2 s with 2.2 s on the (fixed) deadline: the query still runs, clamped to 2 s.
    orch = _orchestrator()
    orch._value_provider = _SlowValues(1.2)

    response = await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo"), deadline=_deadline(2.2))

    assert response.result.tier == 1
    assert orch._query_executor.execute.call_args.kwargs["timeout_seconds"] == 2


@pytest.mark.asyncio
async def test_fragment_deadline_exhausted_before_tier1_skips_the_query_and_falls_through() -> None:
    orch = _orchestrator()
    trace = TraceCollector()

    response = await orch.resolve(
        InvokeRequest(query=_QUESTION, namespace="demo"), trace=trace, deadline=_deadline(0.0)
    )

    assert response.result.tier == 2
    orch._query_executor.execute.assert_not_awaited()
    _tier2(orch).assert_awaited_once()
    assert _step(trace, "t1.execute", "skipped").detail == {
        "reason": "request deadline exhausted",
        "remainingSeconds": 0.0,
    }


@pytest.mark.asyncio
async def test_fragment_deadline_exhausted_with_tier1_pinned_is_no_result() -> None:
    orch = _orchestrator()

    with pytest.raises(NoResultError) as raised:
        await orch.resolve(
            InvokeRequest(query=_QUESTION, namespace="demo", options={"tierOverride": 1}), deadline=_deadline(0.0)
        )

    assert raised.value.status_code == 404
    orch._query_executor.execute.assert_not_awaited()
    _tier2(orch).assert_not_awaited()


@pytest.mark.asyncio
async def test_fragment_deadline_running_out_during_matching_skips_the_query_and_falls_through() -> None:
    orch = _orchestrator()
    orch._value_provider = _SlowValues(0.2)
    trace = TraceCollector()

    response = await orch.resolve(
        InvokeRequest(query=_QUESTION, namespace="demo"), trace=trace, deadline=Deadline(budget_s=1.0)
    )

    assert response.result.tier == 2
    orch._query_executor.execute.assert_not_awaited()
    assert 0 <= _step(trace, "t1.execute", "skipped").detail["remainingSeconds"] < 1


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [0.999, 1.0])
async def test_fragment_skip_threshold_is_one_second(remaining: float) -> None:
    orch = _orchestrator()

    await orch.resolve(InvokeRequest(query=_QUESTION, namespace="demo"), deadline=_deadline(remaining))

    if remaining < 1:
        orch._query_executor.execute.assert_not_awaited()
    else:
        assert orch._query_executor.execute.call_args.kwargs["timeout_seconds"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_ms", [1, 500, 1000])
async def test_fragment_caller_timeout_of_one_second_or_less_never_runs_the_query(timeout_ms: int) -> None:
    orch = _orchestrator()
    request = InvokeRequest(query=_QUESTION, namespace="demo", options={"timeoutMs": timeout_ms})

    response = await orch.resolve(request, deadline=main_mod._build_deadline(request))

    assert response.result.tier == 2
    orch._query_executor.execute.assert_not_awaited()


# --- the blocking handler ----------------------------------------------------------


async def _blocking(monkeypatch: pytest.MonkeyPatch, orchestrator) -> list[dict]:
    monkeypatch.setattr(main_mod, "_orchestrator", orchestrator)
    request = InvokeRequest(query=_QUESTION, namespace="demo")
    return [event async for event in main_mod._handle_blocking_query(request, "req-1")]


@pytest.mark.asyncio
async def test_blocking_handler_returns_the_fragment_executor_timeout_as_502(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = _orchestrator()
    orch._query_executor.execute.side_effect = AthenaTimeoutError("timed out")

    (event,) = await _blocking(monkeypatch, orch)

    assert set(event) == {"error", "message", "requestId", "statusCode", "metadata"}
    assert event["error"] == "DataSourceUnavailableError"
    assert event["message"] == _FAILED.format("AthenaTimeoutError")
    assert event["requestId"] == "req-1"
    assert event["statusCode"] == 502
    assert isinstance(event["metadata"]["totalMs"], int)


@pytest.mark.asyncio
async def test_outer_timeout_while_the_fragment_query_runs_is_504(monkeypatch: pytest.MonkeyPatch) -> None:
    orch = _orchestrator()
    started = asyncio.Event()

    async def hangs(*_args, **_kwargs):
        started.set()
        await asyncio.sleep(10)

    orch._query_executor.execute.side_effect = hangs
    monkeypatch.setattr(main_mod, "RESOLVE_TIMEOUT_S", 1.5)

    (event,) = await _blocking(monkeypatch, orch)

    assert started.is_set()
    assert event["error"] == "TimeoutError"
    assert event["statusCode"] == 504
    orch._metric_resolver.match.assert_not_called()
