# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Routing on a namespace with tables and no documents.

Its tables answer everything it can answer: a part the classifier sent to
documents goes to the tables, and a hard question that only the tables can serve
is answered by Tier 2 (whose SQL agent explores the schema) rather than deep
reasoning, which has only the same SQL there and returns prose without rows.
"""

from __future__ import annotations

import pytest
from coa_serve.router import (
    ConceptMatches,
    DocumentMatches,
    Operation,
    PlanKind,
    QueryIntent,
    QuestionPart,
    Relation,
    RouterFlags,
    Tier,
    decide,
)

pytestmark = pytest.mark.unit

_ALL = (Tier.METRIC, Tier.STRUCTURED, Tier.KNOWLEDGE)


def _intent(**kw) -> QueryIntent:
    return QueryIntent(flags=RouterFlags(**kw))


def _decide(intent, *, has_documents, nested=False):
    return decide(
        ConceptMatches(),
        DocumentMatches(),
        intent,
        _ALL,
        has_documents=has_documents,
        tables_only=not has_documents,
        nested=nested,
    )


def test_a_hard_table_question_stays_on_tier_2_without_documents():
    intent = _intent(tiers=(Tier.STRUCTURED,), operation=Operation.AGGREGATE, complex=True, exhaustive=True)
    d = _decide(intent, has_documents=False)
    assert d.kind is PlanKind.SINGLE_TIER
    assert d.tiers == (Tier.STRUCTURED,)


def test_the_same_question_with_documents_still_goes_to_deep_reasoning():
    intent = _intent(tiers=(Tier.STRUCTURED,), operation=Operation.AGGREGATE, complex=True, exhaustive=True)
    assert _decide(intent, has_documents=True).kind is PlanKind.AGENTIC


def test_a_causal_question_still_reasons_without_documents():
    intent = _intent(tiers=(Tier.STRUCTURED,), operation=Operation.CAUSAL)
    assert _decide(intent, has_documents=False).kind is PlanKind.AGENTIC


def test_a_documents_part_goes_to_the_tables_without_documents():
    parts = (
        QuestionPart(text="how many double bonds does TR006 have", tiers=(Tier.STRUCTURED,)),
        QuestionPart(text="is TR006 carcinogenic", tiers=(Tier.KNOWLEDGE,)),
    )
    intent = _intent(
        tiers=(Tier.STRUCTURED, Tier.KNOWLEDGE),
        operation=Operation.MULTI_STEP,
        parts=parts,
        relation=Relation.INDEPENDENT,
    )
    d = _decide(intent, has_documents=False)
    assert d.kind is PlanKind.COMPOUND
    assert [p.tiers for p in d.parts] == [(Tier.STRUCTURED,), (Tier.STRUCTURED,)]


def test_a_documents_part_keeps_its_tier_when_there_are_documents():
    parts = (
        QuestionPart(text="q3 revenue", tiers=(Tier.STRUCTURED,)),
        QuestionPart(text="the travel policy", tiers=(Tier.KNOWLEDGE,)),
    )
    intent = _intent(
        tiers=(Tier.STRUCTURED, Tier.KNOWLEDGE),
        operation=Operation.MULTI_STEP,
        parts=parts,
        relation=Relation.INDEPENDENT,
    )
    d = _decide(intent, has_documents=True)
    assert [p.tiers for p in d.parts] == [(Tier.STRUCTURED,), (Tier.KNOWLEDGE,)]


def test_a_nested_documents_step_runs_on_the_tables_without_documents():
    intent = _intent(tiers=(Tier.KNOWLEDGE,), operation=Operation.LOOKUP)
    d = _decide(intent, has_documents=False, nested=True)
    assert d.kind is PlanKind.SINGLE_TIER
    assert d.tiers == (Tier.STRUCTURED,)


def test_a_top_level_documents_question_is_unchanged_without_documents():
    # A question only documents could answer is left to the existing no-documents rules.
    intent = _intent(tiers=(Tier.KNOWLEDGE,), operation=Operation.LOOKUP)
    d = _decide(intent, has_documents=False)
    assert d.tiers == (Tier.KNOWLEDGE,)
