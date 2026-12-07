# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""HYBRID plan selection in ``decide()`` and its reconcile fallback (router PlanKind.HYBRID)."""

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
    reconcile,
)

pytestmark = pytest.mark.unit

_ALL = (Tier.METRIC, Tier.STRUCTURED, Tier.KNOWLEDGE)
_BOTH = (Tier.STRUCTURED, Tier.KNOWLEDGE)


def _intent(**kw) -> QueryIntent:
    return QueryIntent(flags=RouterFlags(**kw))


def _decide(intent: QueryIntent, allowed=_ALL):
    return decide(ConceptMatches(), DocumentMatches(), intent, allowed)


def test_both_tiers_aggregate_is_hybrid():
    # "How many states ..." narrowed by a narrative condition: structured + knowledge.
    d = _decide(_intent(tiers=_BOTH, operation=Operation.AGGREGATE))
    assert d.kind is PlanKind.HYBRID
    assert d.tiers == _BOTH


def test_both_tiers_list_is_hybrid():
    # "Which makes have had ..." — an exhaustive list the classifier marks complex.
    d = _decide(_intent(tiers=_BOTH, operation=Operation.LOOKUP, complex=True))
    assert d.kind is PlanKind.HYBRID


def test_both_tiers_causal_stays_agentic():
    # A "why" question is left to deep reasoning, which composes the explanation.
    d = _decide(_intent(tiers=_BOTH, operation=Operation.CAUSAL))
    assert d.kind is PlanKind.AGENTIC


def test_structured_only_is_not_hybrid():
    d = _decide(_intent(tiers=(Tier.STRUCTURED,), operation=Operation.AGGREGATE))
    assert d.kind is PlanKind.SINGLE_TIER


def test_both_tiers_but_namespace_cannot_serve_structured_is_not_hybrid():
    # Knowledge-only namespace: no structured tier to build the candidate set.
    d = _decide(_intent(tiers=_BOTH, operation=Operation.AGGREGATE), allowed=(Tier.KNOWLEDGE,))
    assert d.kind is not PlanKind.HYBRID


def test_nested_both_tiers_is_not_hybrid():
    d = decide(
        ConceptMatches(),
        DocumentMatches(),
        _intent(tiers=_BOTH, operation=Operation.AGGREGATE),
        _ALL,
        nested=True,
    )
    assert d.kind is not PlanKind.HYBRID


def test_multi_step_is_not_stolen_by_hybrid():
    # A dependent chain stays a task/deep-reasoning plan, not hybrid.
    parts = (QuestionPart("a", (Tier.STRUCTURED,)), QuestionPart("b", (Tier.KNOWLEDGE,)))
    d = _decide(_intent(tiers=_BOTH, operation=Operation.MULTI_STEP, parts=parts))
    assert d.kind is not PlanKind.HYBRID


def test_reconcile_hybrid_runs_when_both_tiers_runnable():
    d = _decide(_intent(tiers=_BOTH, operation=Operation.AGGREGATE))
    plan = reconcile(d, {Tier.STRUCTURED, Tier.KNOWLEDGE})
    assert plan.kind is PlanKind.HYBRID
    assert plan.tiers == _BOTH


def test_reconcile_hybrid_falls_back_to_agentic_without_structured():
    d = _decide(_intent(tiers=_BOTH, operation=Operation.AGGREGATE))
    plan = reconcile(d, {Tier.KNOWLEDGE})
    assert plan.kind is PlanKind.AGENTIC
    assert Tier.STRUCTURED in plan.dropped_tiers


def test_reconcile_hybrid_no_source_when_nothing_runnable():
    d = _decide(_intent(tiers=_BOTH, operation=Operation.AGGREGATE))
    plan = reconcile(d, set())
    assert plan.kind is PlanKind.NO_SOURCE


@pytest.mark.parametrize("operation", [Operation.COMPARE, Operation.DEFINITION])
def test_a_comparison_or_definition_is_not_hybrid(operation):
    d = _decide(_intent(tiers=_BOTH, operation=operation, complex=True))
    assert d.kind is not PlanKind.HYBRID


def test_combining_parts_are_not_hybrid():
    parts = (
        QuestionPart(text="Q3 accident count", tiers=(Tier.STRUCTURED,)),
        QuestionPart(text="what the reports say about it", tiers=(Tier.KNOWLEDGE,)),
    )
    d = _decide(_intent(tiers=_BOTH, operation=Operation.AGGREGATE, parts=parts, relation=Relation.COMBINE))
    assert d.kind is PlanKind.AGENTIC


@pytest.mark.parametrize("relation", [Relation.COMBINE, Relation.INDEPENDENT, None])
def test_a_single_part_question_is_hybrid_whatever_its_relation(relation):
    # The classifier is told to pick combine when unsure, and it keeps that relation on a
    # single-part reply; the hybrid question itself combines rows with a report condition.
    kw = {} if relation is None else {"relation": relation}
    d = _decide(_intent(tiers=_BOTH, operation=Operation.AGGREGATE, **kw))
    assert d.kind is PlanKind.HYBRID
    one_part = (QuestionPart(text="Cessna accidents whose report cites icing", tiers=_BOTH),)
    d = _decide(_intent(tiers=_BOTH, operation=Operation.LOOKUP, parts=one_part, relation=Relation.COMBINE))
    assert d.kind is PlanKind.HYBRID


def test_a_governed_metric_question_is_not_hybrid():
    d = _decide(_intent(tiers=(Tier.METRIC, Tier.STRUCTURED, Tier.KNOWLEDGE), operation=Operation.AGGREGATE))
    assert d.kind is PlanKind.AGENTIC
