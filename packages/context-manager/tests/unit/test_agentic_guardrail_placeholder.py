# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The writer-first SQL agent never returns SQL that filters on a masked value.

The primary guardrail anonymizes NAME (and EMAIL, PHONE, ...) in the question, so
"total royalties for Saltmarsh Requiem" reaches the agent's SQL writer as
"... for {NAME} ...". The agent runs the statement as part of its loop and, for an
aggregate, gets 0.00 at high confidence. That must fail as a generation, exactly
as the flat NL->SQL strategy already refuses it (see
``test_nl_to_sql_guardrail_placeholder``), not become a confident wrong answer.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.step_ids import StepId
from coa_serve.tier2.nl_to_sql import agentic_strategy as agentic_module
from coa_serve.tier2.nl_to_sql.agentic_strategy import AgenticStrategy
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

_QUESTION = "What were the total royalties reported for Saltmarsh Requiem under LA-450?"
_MASKED_SQL = (
    "SELECT SUM(rs.royalty_amount_usd) AS total FROM royalty_statement rs "
    "JOIN license_agreement la ON rs.license_agreement_id = la.license_agreement_id "
    "JOIN title t ON la.title_id = t.title_id "
    "WHERE la.agreement_code = 'LA-450' AND t.title_name = '{NAME}'"
)
_CLEAN_SQL = "SELECT SUM(royalty_amount_usd) AS total FROM royalty_statement WHERE agreement_code = 'LA-450'"


def _outcome(sql: str, *, masked_literal: bool = False, succeeded: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        denied_reason=None,
        duration_ms=5,
        succeeded=succeeded,
        confidence=0.95,
        tables=["royalty_statement", "title"],
        executed_sql=sql,
        row_count=1,
        rows=[{"total": 0}],
        columns=["total"],
        data_source_id="ds-1",
        masked_literal=masked_literal,
        unavailable=False,
    )


def _strategy(monkeypatch: pytest.MonkeyPatch, outcome: SimpleNamespace) -> tuple[AgenticStrategy, AsyncMock]:
    run = AsyncMock(return_value=outcome)
    monkeypatch.setattr(agentic_module, "SqlAgent", MagicMock(return_value=SimpleNamespace(run=run)))
    monkeypatch.setattr(agentic_module, "TableCatalog", MagicMock())
    monkeypatch.setattr(agentic_module, "SqlAuthoringTool", MagicMock())
    strategy = AgenticStrategy(
        sql_generator=MagicMock(),
        firewall=MagicMock(),
        query_executor=MagicMock(),
        vector_client=MagicMock(),
    )
    return strategy, run


def _context() -> StrategyContext:
    return StrategyContext(
        embedding=[0.1] * 10,
        profile={"userId": "user-1"},
        options={"dataSourceId": "ds-1"},
        trace=TraceCollector(),
    )


def _failed_reasons(context: StrategyContext) -> list[str]:
    return [
        step["detail"]["reason"]
        for step in context.trace.steps_serializable
        if step.get("step") == StepId.T2_SQL_FAILED and isinstance(step.get("detail"), dict)
    ]


async def test_agent_declines_when_a_statement_filtered_on_a_masked_value(monkeypatch):
    # The chokepoint refused the {NAME} statement and the agent flagged it; nothing ran.
    strategy, run = _strategy(monkeypatch, _outcome("", masked_literal=True, succeeded=False))
    context = _context()

    result = await strategy.resolve(_QUESTION, "ns1", context)

    assert result is None
    run.assert_awaited_once()
    assert _failed_reasons(context) == ["guardrail_masked_literal"]


async def test_agent_declines_even_if_it_recovered_with_an_unfiltered_query(monkeypatch):
    # The HIGH case: blocked from the masked filter, the agent "self-corrects" to an
    # unfiltered aggregate that executes cleanly. The flag is terminal, so the broader
    # (wrong) answer is still declined rather than returned.
    strategy, _run = _strategy(monkeypatch, _outcome(_CLEAN_SQL, masked_literal=True, succeeded=True))
    context = _context()

    result = await strategy.resolve(_QUESTION, "ns1", context)

    assert result is None
    assert _failed_reasons(context) == ["guardrail_masked_literal"]


async def test_agent_sql_with_a_clean_literal_still_returns_its_result(monkeypatch):
    strategy, _run = _strategy(monkeypatch, _outcome(_CLEAN_SQL))
    context = _context()

    result = await strategy.resolve(_QUESTION, "ns1", context)

    assert result is not None
    assert result.sql == _CLEAN_SQL
    assert _failed_reasons(context) == []
