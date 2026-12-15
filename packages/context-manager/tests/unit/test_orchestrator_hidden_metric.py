# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A metric the caller's grant hides reads as a missing one on the legacy single-metric path too.

The fragment path already drops hidden definitions before it matches. The legacy match must do the same, or a question
naming a hidden metric exactly gets a 403 while a name that does not exist gets an ordinary answer or decline, and
the caller can tell which metrics exist. The grant check before execution stays as a second line of defence.
"""

from __future__ import annotations

import pytest
from coa_serve.exceptions import AccessDeniedError
from coa_serve.models import InvokeRequest
from coa_serve.tier1.metric_resolver import MetricMatch, MetricResolver

from .conftest import SEED_METRICS_FINANCE
from .test_orchestrator import _make_orchestrator

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

QUESTION = "what is the total revenue"
REVENUE, COST = SEED_METRICS_FINANCE


def _orchestrator(seed: list[dict]):
    """An orchestrator over a real metric resolver holding ``seed``; every tier after Tier 1 is mocked."""
    orch = _make_orchestrator(metric_found=True)
    orch._metric_resolver = MetricResolver(seed=seed)
    return orch


def _request(allowed: list[str] | None, query: str = QUESTION) -> InvokeRequest:
    profile: dict = {"userId": "alice@example.com"}
    if allowed is not None:
        profile["allowedMetrics"] = allowed
    return InvokeRequest(query=query, namespace="finance", profile=profile)


def _outcome(response) -> tuple:
    """What a caller can observe of an answer: tier, answer, rows and each trace step's status."""
    result = response.result
    return (
        result.tier,
        result.synthesized_answer,
        result.result_rows,
        [(s.step, s.status) for s in result.trace or []],
    )


@pytest.mark.parametrize("allowed", [["m-cost"], ["total_cost"], []])
async def test_a_hidden_metric_named_exactly_is_not_a_403(allowed: list[str]) -> None:
    orch = _orchestrator([REVENUE, COST])
    response = await orch.resolve(_request(allowed))
    assert response.result.tier != 1
    orch._query_executor.execute.assert_not_awaited()


@pytest.mark.parametrize("query", [QUESTION, "what is revenue", "what is the total revnue"])  # name, synonym, near miss
async def test_a_hidden_metric_and_a_missing_one_give_the_same_outcome(query: str) -> None:
    hidden = _orchestrator([REVENUE, COST])
    missing = _orchestrator([COST])
    seen = await hidden.resolve(_request(["m-cost"], query))
    absent = await missing.resolve(_request(["m-cost"], query))
    assert _outcome(seen) == _outcome(absent)
    assert hidden._query_executor.execute.await_count == missing._query_executor.execute.await_count == 0


async def test_a_granted_metric_still_answers() -> None:
    orch = _orchestrator([REVENUE, COST])
    response = await orch.resolve(_request(["m-revenue"]))
    assert response.result.tier == 1
    orch._query_executor.execute.assert_awaited_once()


async def test_an_unrestricted_grant_still_answers() -> None:
    orch = _orchestrator([REVENUE, COST])
    assert (await orch.resolve(_request(None))).result.tier == 1


async def test_two_metrics_one_of_them_hidden_reads_as_naming_one_metric() -> None:
    # Naming two metrics is a multi-metric bypass; with one hidden it reads as naming one, as if only that existed.
    orch = _orchestrator([REVENUE, COST])
    hidden_one = await orch.resolve(_request(["m-cost"], "what is revenue and total cost"))
    missing_one = await _orchestrator([COST]).resolve(_request(["m-cost"], "what is revenue and total cost"))
    assert _outcome(hidden_one) == _outcome(missing_one)


async def test_a_resolver_that_returns_a_hidden_metric_anyway_is_still_denied() -> None:
    # The second line of defence: whatever the resolver returns, a metric outside the grant is never executed.
    orch = _make_orchestrator(metric_found=True)
    orch._metric_resolver.match.return_value = MetricMatch(
        found=True, metric_id="m-revenue", metric_name="total_revenue", sql_template="SELECT 1", columns=["total"]
    )
    with pytest.raises(AccessDeniedError):
        await orch.resolve(_request(["m-cost"]))
    orch._query_executor.execute.assert_not_awaited()


def _fragment_over_a_legacy_metric(legacy: list[dict]):
    """A real resolver holding ``legacy`` metrics and one composed (fragment) metric; the executor is mocked."""
    from coa_serve.tier1.value_index import StaticValueProvider
    from coa_serve.tier1.values import MappingValueResolver

    from tests.unit.test_orchestrator_fragment import _DEF, _fragment_orch

    orch = _fragment_orch()
    resolver = MetricResolver(seed=legacy)
    resolver.fragment_definitions = lambda namespace: [_DEF]  # type: ignore[method-assign]
    orch._metric_resolver = resolver
    orch._value_provider = StaticValueProvider(MappingValueResolver({"jazz": "genre"}))
    return orch


LEGACY_MEMBERS = {
    "metric_id": "demo:member_total",
    "name": "member_total",
    "sql_template": "SELECT COUNT(*) AS member_total FROM members",
    "synonyms": ["members"],
    "namespace": "demo",
    "data_source_id": "ds-music",
    "columns": ["member_total"],
}


async def test_a_hidden_legacy_metric_does_not_stop_the_fragment_path_composing() -> None:
    # The fragment path steps aside for a legacy metric the question names exactly; a hidden one must not make it.
    request = InvokeRequest(
        query="how many members listen to jazz",
        namespace="demo",
        profile={"userId": "alice@example.com", "allowedMetrics": ["demo:listens_to"]},
    )
    hidden = _fragment_over_a_legacy_metric([LEGACY_MEMBERS])
    missing = _fragment_over_a_legacy_metric([])
    seen, absent = await hidden.resolve(request), await missing.resolve(request)
    assert seen.result.tier == 1 and _outcome(seen) == _outcome(absent)
    assert hidden._query_executor.execute.call_args_list == missing._query_executor.execute.call_args_list


async def test_a_granted_legacy_metric_still_wins_over_the_fragment_path() -> None:
    request = InvokeRequest(
        query="how many members listen to jazz",
        namespace="demo",
        profile={"userId": "alice@example.com", "allowedMetrics": ["demo:listens_to", "demo:member_total"]},
    )
    orch = _fragment_over_a_legacy_metric([LEGACY_MEMBERS])
    await orch.resolve(request)
    assert all(".genre = 'jazz'" not in c.args[0] for c in orch._query_executor.execute.call_args_list)
