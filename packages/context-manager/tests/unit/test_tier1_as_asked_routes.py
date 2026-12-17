# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""With governed or graph Tier 1 wired, a complete chat question is answered as asked, a follow-up as rewritten."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.clients.sources_registry import SourceComposition
from coa_serve.models import ConfidenceScore, InvokeRequest, InvokeResponse, QueryResult
from coa_serve.tier1.governed_route import GovernedCatalogReader, GovernedTier1
from coa_serve.tier1.graph.route import GraphOutcome
from coa_serve.tier1.matcher.llm import LLMMatcher, ProposedIntent

from .metric_route_stub import route_client
from .test_governed_route import API, NS, TOKEN, _body, _Route, _tier1
from .test_orchestrator_routing import _build

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_EARLIER = ["How many customers bought jazz?"]


def _bought(genre: str) -> dict:
    return {"entity": "customer", "segments": [{"segment": "boughtGenre", "params": {"genre": genre}}], "read": "count"}


def _chat(rewrite: str, *backends: StructuredBackend):
    verdict = json.dumps({"tiers": ["metric"], "operation": "lookup", "resolved_query": rewrite})
    composition = SourceComposition(
        has_structured_source=True,
        has_unstructured_source=False,
        structured_backends=frozenset(backends or {StructuredBackend.SQL}),
    )
    return _build(verdict=verdict, composition=composition)


async def _ask(orch, question: str):
    history = [{"role": "user", "content": q} for q in _EARLIER]
    return await orch.resolve(
        InvokeRequest(query=question, namespace=NS), conversation_history=history, authorization=TOKEN
    )


class _ModelReads:
    """A model stand-in that reads each question as a person would: a count only when the question asks one."""

    async def extract(self, question: str, catalog: object, values: object, language: str) -> ProposedIntent:
        genre = "rap" if "rap" in question else "jazz"
        read = "count" if question.startswith("How many") else "members"
        subjects = ["customers"] if "customers" in question else []
        return ProposedIntent.model_validate(
            {"conditions": [{"metric": "boughtGenre", "params": {"genre": genre}}], "read": read, "subjects": subjects}
        )


async def _calls(question: str, rewrite: str, *, model: bool = False) -> list[dict]:
    """The governed calls a chat sends for ``question``, when the classifier rewrites it as ``rewrite``."""
    env = _chat(rewrite)
    route = _Route(_body(True))
    if model:
        client = route_client(route, API)
        env.orch._governed_tier1 = GovernedTier1(client, GovernedCatalogReader(client), LLMMatcher(_ModelReads()))
    else:
        env.orch._governed_tier1 = _tier1(route)
    response = await _ask(env.orch, question)
    assert response.result.tier == 1
    return route.calls


@pytest.mark.parametrize("model", [False, True], ids=["spacy", "llm"])
@pytest.mark.parametrize("question", ["Bought rap?", "And bought rap?"])
async def test_a_follow_up_fragment_is_answered_as_rewritten(question: str, model: bool) -> None:
    assert await _calls(question, "How many customers bought rap?", model=model) == [_bought("Hip Hop/Rap")]


@pytest.mark.parametrize("model", [False, True], ids=["spacy", "llm"])
async def test_a_complete_question_is_answered_as_asked(model: bool) -> None:
    # The classifier's rewrite is wrong here (it keeps the earlier genre); the question names its own.
    rewrite = "How many customers bought jazz?"
    assert await _calls("How many customers bought rap?", rewrite, model=model) == [_bought("Hip Hop/Rap")]


async def test_graph_tier_1_which_cannot_tell_a_follow_up_is_only_asked_the_rewrite() -> None:
    env = _chat("How many customers bought rap?", StructuredBackend.SQL, StructuredBackend.RDF_SPARQL)
    answer = InvokeResponse(result=QueryResult(tier=1, confidence=ConfidenceScore(score=1.0, rationale="g"), trace=[]))
    graph = MagicMock()
    graph.resolve = AsyncMock(return_value=GraphOutcome(response=answer))
    env.orch._graph_tier1 = graph
    await _ask(env.orch, "Bought rap?")
    assert [c.args[0].query for c in graph.resolve.await_args_list] == ["How many customers bought rap?"]


async def test_the_trace_marks_where_the_as_asked_attempt_ends_and_the_rewrite_starts() -> None:
    env = _chat("How many customers bought rap?")
    env.orch._governed_tier1 = _tier1(_Route(_body(True)))
    response = await _ask(env.orch, "Bought rap?")
    steps = [(s.step, s.status) for s in response.result.trace]
    boundary = steps.index(("t1.metric_match", "as_asked_declined"))
    assert ("t1.governed_match", "declined") in steps[:boundary]
    assert ("t1.governed_match", "success") in steps[boundary:]
    assert response.result.trace[boundary].detail == {"asAsked": True, "reason": "rewrite"}
