# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Answers are unchanged by Tier-2 drop visibility (#1774).

Twelve deterministic fixtures (F1-F12) drive ``Orchestrator.resolve`` on the
cascade and the routed paths with stubbed strategies and LLMs, and compare what
answered (tier, execution mode, outcome code, rows, confidence and the stubbed
synthesized answer) with a baseline recorded on the code before the change
(``fixtures/wi1774_answers_baseline.json``). Drop visibility may add fields,
trace text and log values; it must not change any of these.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.models import InvokeRequest, InvokeResponse
from coa_serve.tier2.strategy import StrategyOption, StrategyResult, StructuredQueryTier

from .test_orchestrator import _make_orchestrator
from .test_orchestrator_routing import (
    _COMPOUND_STRUCTURED_KNOWLEDGE,
    _build,
    _composition,
    _request,
    _RoutingLLM,
    _tier3_result,
)

pytestmark = pytest.mark.unit

BASELINE_PATH = Path(__file__).parent / "fixtures" / "wi1774_answers_baseline.json"

_STRUCTURED_VERDICT = '{"tiers": ["structured"], "operation": "lookup"}'
_FIVE_ROWS = [{"id": str(i)} for i in range(1, 6)]
_THREE_ROWS = [{"id": str(i)} for i in range(1, 4)]


def _result(*, rows: list[dict], confidence: float, strategy: str = StrategyOption.ONTOP) -> StrategyResult:
    return StrategyResult(
        sql="SELECT id FROM claims",
        rows=rows,
        columns=["id"],
        confidence=confidence,
        strategy_name=strategy,
        trace_steps=[],
        ontop_assembly=strategy == StrategyOption.ONTOP,
        sparql="SELECT ?x WHERE { ?x a :Claim }" if strategy == StrategyOption.ONTOP else "",
        row_count=len(rows),
        truncated=False,
        retrieved_tables=[],
        expanded_tables=[],
        ontology_version="",
    )


def _field_refusal(confidence: float) -> StrategyResult:
    text = "NOT_ANSWERABLE_FIELD: no column holds a satisfaction score"
    refusal = _result(rows=[{"answer": text}], confidence=confidence, strategy=StrategyOption.NL_TO_SQL)
    refusal.sql = f"SELECT '{text}' AS answer"
    refusal.columns = ["answer"]
    return refusal


def _strategy(name: str, result: StrategyResult | None) -> MagicMock:
    strategy = MagicMock()
    strategy.name = name
    strategy.supported_backends = frozenset({StructuredBackend.SQL})
    strategy.resolve = AsyncMock(return_value=result)
    return strategy


def _snapshot(response: InvokeResponse) -> dict:
    result = response.result
    return {
        "tier": result.tier,
        "executionMode": result.execution_mode,
        "outcomeCode": result.outcome_code,
        "resultRows": result.result_rows,
        "confidence": result.confidence.score,
        "synthesizedAnswer": result.synthesized_answer,
    }


async def _cascade(confidence: float, *, options: dict | None = None) -> dict:
    orch = _make_orchestrator()
    orch._structured_query_tier = StructuredQueryTier(
        strategies=[_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=confidence))]
    )
    request = InvokeRequest(query="Show all claims", namespace="demo", options=options or {})
    return _snapshot(await orch.resolve(request))


async def f1() -> dict:
    return await _cascade(0.0)


async def f2() -> dict:
    return await _cascade(0.29)


async def f3() -> dict:
    return await _cascade(0.3)


async def f4() -> dict:
    return await _cascade(0.9)


async def f9() -> dict:
    return await _cascade(0.1, options={"tierOverride": 2})


async def f10() -> dict:
    orch = _make_orchestrator()
    orch._structured_query_tier = StructuredQueryTier(
        strategies=[
            _strategy(StrategyOption.NL_TO_SQL, _result(rows=[], confidence=0.1, strategy=StrategyOption.NL_TO_SQL)),
            _strategy(StrategyOption.ONTOP, _result(rows=[], confidence=0.2)),
        ]
    )
    request = InvokeRequest(query="Show all claims", namespace="demo")
    return _snapshot(await orch.resolve(request))


async def f11() -> dict:
    # No sources registry: the namespace is treated as having documents, so a FIELD
    # refusal falls through to Tier 3.
    orch = _make_orchestrator()
    orch._structured_query_tier = StructuredQueryTier(
        strategies=[_strategy(StrategyOption.NL_TO_SQL, _field_refusal(0.1))]
    )
    request = InvokeRequest(query="Customer satisfaction score", namespace="demo")
    return _snapshot(await orch.resolve(request))


def _writer_first(writer: StrategyResult, agent: StrategyResult | None = None, agent_error: Exception | None = None):
    env = _build(verdict=_STRUCTURED_VERDICT, strategy_result=writer)
    assert env.orch._routed_sql_mode == "writer_first"
    assert env.orch._routed_sql_agent_below == 0.6
    env.deep_strategy.resolve = AsyncMock(return_value=agent, side_effect=agent_error)
    return env


async def f5() -> dict:
    env = _writer_first(
        _result(rows=_FIVE_ROWS, confidence=0.0),
        agent=_result(rows=_THREE_ROWS, confidence=0.6, strategy=StrategyOption.DEEP_REASONING),
    )
    snapshot = _snapshot(await env.orch.resolve(_request()))
    env.deep_strategy.resolve.assert_awaited_once()
    return snapshot


async def f6() -> dict:
    env = _writer_first(_result(rows=_FIVE_ROWS, confidence=0.29), agent_error=RuntimeError("agent down"))
    snapshot = _snapshot(await env.orch.resolve(_request()))
    env.deep_strategy.resolve.assert_awaited_once()
    env.agentic.resolve.assert_awaited_once()
    return snapshot


async def f7() -> dict:
    env = _writer_first(
        _result(rows=_FIVE_ROWS, confidence=0.3),
        agent=_result(rows=[], confidence=0.9, strategy=StrategyOption.DEEP_REASONING),
    )
    snapshot = _snapshot(await env.orch.resolve(_request()))
    env.deep_strategy.resolve.assert_awaited_once()
    return snapshot


async def f8() -> dict:
    env = _writer_first(_result(rows=_FIVE_ROWS, confidence=0.9))
    snapshot = _snapshot(await env.orch.resolve(_request()))
    env.deep_strategy.resolve.assert_not_awaited()
    return snapshot


async def f12() -> dict:
    classifier = _RoutingLLM(
        default=_COMPOUND_STRUCTURED_KNOWLEDGE,
        by_question={"revenue": _STRUCTURED_VERDICT, "policy": '{"tiers": ["knowledge"], "operation": "lookup"}'},
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_result(rows=_FIVE_ROWS, confidence=0.1),
        knowledge_result=_tier3_result(answer="Travel is reimbursed.", passages=True),
    )
    env.deep_strategy.resolve = AsyncMock(return_value=None)
    snapshot = _snapshot(await env.orch.resolve(_request("net revenue and travel policy?")))
    # The part ran the writer, then the agent's one attempt, and never escalated.
    env.strategy.resolve.assert_awaited_once()
    env.deep_strategy.resolve.assert_awaited_once()
    env.agentic.resolve.assert_not_awaited()
    return snapshot


FIXTURES: dict[str, Callable[[], Awaitable[dict]]] = {
    "F1": f1,
    "F2": f2,
    "F3": f3,
    "F4": f4,
    "F5": f5,
    "F6": f6,
    "F7": f7,
    "F8": f8,
    "F9": f9,
    "F10": f10,
    "F11": f11,
    "F12": f12,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture_id", list(FIXTURES))
async def test_answer_matches_the_pre_change_baseline(fixture_id):
    baseline = json.loads(BASELINE_PATH.read_text())
    assert await FIXTURES[fixture_id]() == baseline[fixture_id]
