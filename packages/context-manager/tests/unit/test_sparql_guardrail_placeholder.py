# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 2 never runs SPARQL that filters on a value the PII guardrail masked.

The primary guardrail anonymizes NAME (and EMAIL, PHONE, ...) in the question, so
a name in "royalties for Saltmarsh Requiem" reaches the NL->SPARQL writer as
``{NAME}``. SPARQL comparing a label with ``"{NAME}"`` matches no row and answers
a different question than the one asked. It must fail as a generation instead,
the SPARQL analogue of the flat NL->SQL gate (see
``test_nl_to_sql_guardrail_placeholder``) and the Ontop path shared by Deep
Reasoning's ``nl_to_sparql`` tool.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.step_ids import StepId
from coa_serve.tier2.guardrail_placeholders import masked_literal_in_sparql
from coa_serve.tier2.ontop.strategy import OntopStrategy
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

_QUESTION = "What were the total royalties reported for Saltmarsh Requiem?"
_MASKED_SPARQL = (
    "PREFIX ex: <http://example.com/>\n"
    "SELECT (SUM(?amount) AS ?total) WHERE {\n"
    "  ?s ex:titleName ?name ; ex:royaltyAmount ?amount .\n"
    '  FILTER(?name = "{NAME}")\n'
    "}"
)
_CLEAN_SPARQL = (
    "PREFIX ex: <http://example.com/>\n"
    "SELECT (SUM(?amount) AS ?total) WHERE {\n"
    "  ?s ex:titleName ?name ; ex:royaltyAmount ?amount .\n"
    '  FILTER(?name = "Saltmarsh Requiem")\n'
    "}"
)


@pytest.mark.parametrize(
    "sparql",
    [
        'FILTER(?name = "{NAME}")',
        "FILTER(?name = '{NAME}')",
        'FILTER(?email = "{EMAIL}")',
        '?s ex:name """{NAME}""" .',
        '?s ex:name "{NAME}"@en .',
        '?s ex:name "{NAME}"^^xsd:string .',
        '?s ex:ssn "{US_SOCIAL_SECURITY_NUMBER}" .',
        '?s ex:note "he said \\"{NAME}\\" here" .',  # escaped quotes inside the literal
        "?s ex:note 'it\\'s {NAME} again' .",  # escaped single quote before the placeholder
    ],
)
def test_masked_literal_in_sparql_detects_placeholders_in_string_literals(sparql):
    assert masked_literal_in_sparql(sparql)


@pytest.mark.parametrize(
    "sparql",
    [
        "SELECT ?s WHERE { ?s ?p ?o }",
        'FILTER(?name = "Saltmarsh Requiem")',
        'FILTER(?status = "{ACTIVE}")',
        'FILTER(?name = "{name}")',
        "SELECT ?s WHERE { ?s ex:name ?NAME }",
    ],
)
def test_masked_literal_in_sparql_ignores_other_braces(sparql):
    assert not masked_literal_in_sparql(sparql)


def _translation(sparql: str) -> SimpleNamespace:
    return SimpleNamespace(valid=True, sparql=sparql, error=None, confidence=0.9, trace_steps=[])


def _strategy(translation: SimpleNamespace) -> tuple[OntopStrategy, AsyncMock, AsyncMock, AsyncMock]:
    nl_to_sparql = MagicMock()
    translate = AsyncMock(return_value=translation)
    nl_to_sparql.translate = translate
    vkg_translator = MagicMock()
    vkg_translator.known_skew.return_value = None
    strategy = OntopStrategy(
        nl_to_sparql=nl_to_sparql,
        vkg_translator=vkg_translator,
        vector_client=None,
        oss_ontology_index="",
        metric_resolver=MagicMock(),
    )
    with_stored_names = AsyncMock(return_value=translation)
    resolve_with_retry = AsyncMock(return_value=None)
    strategy._with_stored_names = with_stored_names
    strategy._resolve_with_retry = resolve_with_retry
    return strategy, translate, with_stored_names, resolve_with_retry


def _context() -> StrategyContext:
    # No embedding: the vector search is skipped so the translation mock drives the test.
    return StrategyContext(embedding=None, profile={"userId": "user-1"}, options={}, trace=TraceCollector())


def _failed_reasons(context: StrategyContext) -> list[str]:
    return [
        step["detail"]["reason"]
        for step in context.trace.steps_serializable
        if step.get("step") == StepId.T2_VKG_FAILED and isinstance(step.get("detail"), dict)
    ]


async def test_sparql_filtering_on_a_masked_name_is_never_executed():
    strategy, _translate, with_stored_names, resolve_with_retry = _strategy(_translation(_MASKED_SPARQL))
    context = _context()

    result = await strategy.resolve(_QUESTION, "ns1", context)

    assert result is None
    resolve_with_retry.assert_not_awaited()
    with_stored_names.assert_not_awaited()
    assert _failed_reasons(context) == ["guardrail_masked_literal"]


async def test_clean_sparql_is_resolved_as_usual():
    strategy, _translate, with_stored_names, resolve_with_retry = _strategy(_translation(_CLEAN_SPARQL))
    context = _context()

    await strategy.resolve(_QUESTION, "ns1", context)

    # No masked literal: the strategy proceeds into name resolution and execution.
    with_stored_names.assert_awaited_once()
    resolve_with_retry.assert_awaited()
    assert _failed_reasons(context) == []


async def test_a_stored_name_rewrite_that_introduces_a_placeholder_is_also_gated():
    # The first translation is clean, but the stored-name rewrite (a re-translation)
    # comes back masked. The query that would actually run is gated, so it is never executed.
    strategy, _translate, with_stored_names, resolve_with_retry = _strategy(_translation(_CLEAN_SPARQL))
    with_stored_names.return_value = _translation(_MASKED_SPARQL)  # a different, masked translation object
    context = _context()

    result = await strategy.resolve(_QUESTION, "ns1", context)

    assert result is None
    with_stored_names.assert_awaited_once()
    resolve_with_retry.assert_not_awaited()
    assert _failed_reasons(context) == ["guardrail_masked_literal"]
