# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed Tier 1 runs first in Tier 1, with the caller's token; a decline leaves the steps after it unchanged."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.clients.sources_registry import SourceComposition
from coa_serve.exceptions import NoResultError
from coa_serve.models import ConfidenceScore, InvokeRequest, InvokeResponse, QueryResult
from coa_serve.tier1.composer.evaluate import configured_max_members
from coa_serve.tier1.governed_route import UNEVALUATED_NOTE, GovernedOutcome, GovernedRefusal

from .test_orchestrator import _make_orchestrator

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

TOKEN = "Bearer caller-token"


def _answer() -> InvokeResponse:
    return InvokeResponse(
        result=QueryResult(tier=1, confidence=ConfidenceScore(score=1.0, rationale="governed"), trace=[])
    )


def _composition(*backends: StructuredBackend) -> MagicMock:
    registry = MagicMock()
    registry.get_source_composition = AsyncMock(
        return_value=SourceComposition(
            has_structured_source=bool(backends), has_unstructured_source=False, structured_backends=frozenset(backends)
        )
    )
    return registry


def _with_governed(outcome: GovernedOutcome, *backends: StructuredBackend):
    orch, parts = _make_orchestrator(return_parts=True, sources_registry=_composition(*backends) if backends else None)
    governed = AsyncMock()
    governed.resolve.return_value = outcome
    orch._governed_tier1 = governed
    return orch, parts, governed


async def test_a_governed_answer_is_the_response_and_the_fragment_steps_do_not_run() -> None:
    orch, parts, governed = _with_governed(GovernedOutcome(response=_answer(), recognised=True))
    response = await orch.resolve(InvokeRequest(query="q", namespace="ns"), authorization=TOKEN)
    assert response.result.confidence.rationale == "governed"
    assert governed.resolve.await_args.args[1] == TOKEN
    parts["metric_resolver"].match.assert_not_called()


async def test_a_governed_decline_runs_the_fragment_steps_as_before() -> None:
    orch, parts, governed = _with_governed(GovernedOutcome())
    await orch.resolve(InvokeRequest(query="q", namespace="ns"), authorization=TOKEN)
    governed.resolve.assert_awaited_once()
    parts["metric_resolver"].match.assert_awaited()


async def test_a_tier_2_pin_skips_governed_tier_1() -> None:
    orch, _, governed = _with_governed(GovernedOutcome(response=_answer(), recognised=True))
    await orch.resolve(InvokeRequest(query="q", namespace="ns", options={"tierOverride": 2}), authorization=TOKEN)
    governed.resolve.assert_not_called()


async def test_a_recognised_but_unanswered_question_skips_the_legacy_metric_path() -> None:
    # Two entities shaped it, or the engine refused it: the legacy metric path must not answer it instead.
    orch, parts, governed = _with_governed(GovernedOutcome(recognised=True))
    await orch.resolve(InvokeRequest(query="q", namespace="ns"), authorization=TOKEN)
    governed.resolve.assert_awaited_once()
    parts["metric_resolver"].match.assert_not_called()


async def test_a_graph_only_namespace_runs_governed_tier_1_but_no_sql_step() -> None:
    orch, parts, governed = _with_governed(GovernedOutcome(), StructuredBackend.RDF_SPARQL)
    await orch.resolve(InvokeRequest(query="q", namespace="ns"), authorization=TOKEN)
    governed.resolve.assert_awaited_once()
    parts["metric_resolver"].match.assert_not_called()


async def test_a_mixed_namespace_runs_the_sql_steps_after_a_governed_decline() -> None:
    orch, parts, governed = _with_governed(GovernedOutcome(), StructuredBackend.SQL, StructuredBackend.RDF_SPARQL)
    await orch.resolve(InvokeRequest(query="q", namespace="ns"), authorization=TOKEN)
    parts["metric_resolver"].match.assert_awaited()


def _refused() -> GovernedOutcome:
    refusal = GovernedRefusal("housemate", "graph", "graph_source_unusable", "graph source 'tv' is PENDING")
    return GovernedOutcome(recognised=True, refusal=refusal)


async def test_a_governed_refusal_is_reported_on_the_answer_a_later_tier_gives() -> None:
    """The later tier's number is not governed: its answer says a governed definition matched, and why not."""
    orch, _, _ = _with_governed(_refused())
    response = await orch.resolve(InvokeRequest(query="q", namespace="ns"), authorization=TOKEN)
    assert response.result.tier != 1
    assert response.result.metadata["governedRefusal"] == {
        "entity": "housemate",
        "backend": "graph",
        "code": "graph_source_unusable",
        "message": "graph source 'tv' is PENDING",
        "note": UNEVALUATED_NOTE,
    }


async def test_an_unrefused_decline_adds_no_governed_refusal() -> None:
    orch, _, _ = _with_governed(GovernedOutcome())
    response = await orch.resolve(InvokeRequest(query="q", namespace="ns"), authorization=TOKEN)
    assert "governedRefusal" not in (response.result.metadata or {})


async def test_a_pinned_tier_1_names_the_governed_refusal_in_its_no_result() -> None:
    orch, _, _ = _with_governed(_refused())
    with pytest.raises(NoResultError, match="graph_source_unusable"):
        await orch.resolve(InvokeRequest(query="q", namespace="ns", options={"tierOverride": 1}), authorization=TOKEN)


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
async def test_spoken_page_size_uses_the_governed_members_route(sql: bool) -> None:
    from .test_governed_route import NS, _body, _Route, _tier1

    backend = StructuredBackend.SQL if sql else StructuredBackend.RDF_SPARQL
    orch, _ = _make_orchestrator(return_parts=True, sources_registry=_composition(backend))
    route = _Route(_body(sql), answer={"status": "ok", "members": [], "answerExecutions": 1})
    orch._governed_tier1 = _tier1(route)
    request = InvokeRequest(
        query="Give me 10 examples of customers who bought jazz", namespace=NS, options={"maxResults": 3}
    )
    response = await orch.resolve(request, authorization=TOKEN)
    assert response.result.tier == 1
    assert route.calls == [
        {
            "entity": "customer",
            "segments": [{"segment": "boughtGenre", "params": {"genre": "Jazz"}}],
            "read": "members",
        }
        # SQL samples the spoken count; graph reads the complete set and keeps its first 3.
        | ({"maxMembers": 3, "limit": 3} if sql else {"maxMembers": configured_max_members()})
    ]
