# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The native SPARQL strategy never executes SPARQL that filters on a masked value.

`SparqlStrategy` (NL->SPARQL run directly against a graph source) is inserted ahead
of the Ontop strategy for graph namespaces, so it is the first SPARQL path a graph
question hits. The user-query guardrail masks EMAIL/PHONE/SSN/card in the question
itself, so the translator emits e.g. `FILTER(?email = "{EMAIL}")`; that matches no
row and would answer a different question than the one asked. It must fail as a
generation (trace `t2.sparql.failed`, reason `guardrail_masked_literal`), the same
refusal the flat NL->SQL, writer-first agent and Ontop paths already make.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.step_ids import StepId
from coa_serve.tier2.sparql.strategy import SparqlStrategy
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

_QUESTION = "Which records belong to alice@example.com?"
_MASKED_SPARQL = 'PREFIX ex: <http://example.com/>\nSELECT ?s WHERE { ?s ex:email ?email . FILTER(?email = "{EMAIL}") }'
_CLEAN_SPARQL = (
    'PREFIX ex: <http://example.com/>\nSELECT ?s WHERE { ?s ex:email ?email . FILTER(?email = "alice@example.com") }'
)


def _translation(sparql: str) -> SimpleNamespace:
    return SimpleNamespace(valid=True, sparql=sparql, trace_steps=[], tbox_context=None, error=None, confidence=0.9)


def _strategy(translation: SimpleNamespace) -> tuple[SparqlStrategy, AsyncMock, AsyncMock]:
    translator = MagicMock()
    translate = AsyncMock(return_value=translation)
    translator.translate = translate
    strategy = SparqlStrategy(
        translator=translator,
        sources_registry=MagicMock(),
        vector_client=None,
        oss_ontology_index="",
        client_cache=MagicMock(),
        firewall=MagicMock(),
        namespace_authorizer=None,  # _authorize is then a no-op
    )
    resolve_source = AsyncMock(return_value=MagicMock())  # a non-tuple → the pre-gate code would _fail and stop here
    strategy._resolve_source = resolve_source
    return strategy, translate, resolve_source


def _context() -> StrategyContext:
    # No embedding: vector retrieval is skipped so the translator mock drives the test.
    return StrategyContext(embedding=None, profile={"userId": "user-1"}, options={}, trace=TraceCollector())


def _failed_reasons(context: StrategyContext) -> list[str]:
    return [
        step["detail"]["reason"]
        for step in context.trace.steps_serializable
        if step.get("step") == StepId.T2_SPARQL_FAILED and isinstance(step.get("detail"), dict)
    ]


async def test_native_sparql_filtering_on_a_masked_value_is_never_executed():
    strategy, _translate, resolve_source = _strategy(_translation(_MASKED_SPARQL))
    context = _context()

    result = await strategy.resolve(_QUESTION, "ns1", context)

    assert result is None
    resolve_source.assert_not_awaited()
    assert _failed_reasons(context) == ["guardrail_masked_literal"]


async def test_native_sparql_with_a_clean_literal_proceeds_to_execution():
    strategy, _translate, resolve_source = _strategy(_translation(_CLEAN_SPARQL))
    context = _context()

    await strategy.resolve(_QUESTION, "ns1", context)

    # No masked literal: the strategy proceeds past the gate into source resolution.
    resolve_source.assert_awaited_once()
    assert _failed_reasons(context) != ["guardrail_masked_literal"]
