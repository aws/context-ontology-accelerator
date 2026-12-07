# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix A: a nested step that resolves to one tier stays single-tier, not deep reasoning.

A task step or compound part shares its siblings' budget, so an
attribute-of-the-found-entity lookup the classifier marked ``complex`` (or
``exhaustive``) is answered on its one tier rather than escalated to a per-step
deep-reasoning run that would outlast the whole task. A causal step and a
non-nested question keep escalating as before.
"""

from __future__ import annotations

import pytest
from coa_serve.router import (
    ConceptMatches,
    DocumentMatches,
    Operation,
    PlanKind,
    QueryIntent,
    RouterFlags,
    Tier,
    decide,
)

pytestmark = pytest.mark.unit

_ALL = (Tier.METRIC, Tier.STRUCTURED, Tier.KNOWLEDGE)


def _intent(**kw) -> QueryIntent:
    return QueryIntent(flags=RouterFlags(**kw))


def test_nested_complex_single_tier_stays_single_tier():
    intent = _intent(tiers=(Tier.STRUCTURED,), operation=Operation.LOOKUP, complex=True)
    d = decide(ConceptMatches(), DocumentMatches(), intent, _ALL, nested=True)
    assert d.kind is PlanKind.SINGLE_TIER
    assert d.tiers == (Tier.STRUCTURED,)


def test_non_nested_complex_single_tier_still_escalates():
    # The same verdict, not nested, keeps going to deep reasoning (no regression).
    intent = _intent(tiers=(Tier.STRUCTURED,), operation=Operation.LOOKUP, complex=True)
    d = decide(ConceptMatches(), DocumentMatches(), intent, _ALL, nested=False)
    assert d.kind is PlanKind.AGENTIC


def test_nested_exhaustive_knowledge_single_tier_stays_single_tier():
    intent = _intent(tiers=(Tier.KNOWLEDGE,), operation=Operation.AGGREGATE, complex=True, exhaustive=True)
    d = decide(ConceptMatches(), DocumentMatches(), intent, _ALL, nested=True)
    assert d.kind is PlanKind.SINGLE_TIER
    assert d.tiers == (Tier.KNOWLEDGE,)


def test_nested_causal_single_tier_still_reasons():
    intent = _intent(tiers=(Tier.KNOWLEDGE,), operation=Operation.CAUSAL)
    d = decide(ConceptMatches(), DocumentMatches(), intent, _ALL, nested=True)
    assert d.kind is PlanKind.AGENTIC


def test_nested_two_tier_step_is_not_forced_single_tier():
    # Two serveable tiers still go to deep reasoning: the shortcut is one-tier only.
    intent = _intent(tiers=(Tier.STRUCTURED, Tier.KNOWLEDGE), operation=Operation.LOOKUP, complex=True)
    d = decide(ConceptMatches(), DocumentMatches(), intent, _ALL, nested=True)
    assert d.kind is PlanKind.AGENTIC
