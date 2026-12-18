# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A short follow-up never answers on its own with the earlier turn dropped, through the real Tier-1 matcher."""

from __future__ import annotations

from dataclasses import replace

import pytest
from coa_serve.tier1.matcher.base import needs_earlier_turn
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.metric_types import Condition, Read, ResolvedCall

import tests.unit.tier1_answer_harness as harness

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_SEATTLE = "How many big spenders in Seattle?"
_DENVER = "How many customers in Denver?"


@pytest.mark.parametrize(
    "question",
    ["How many in Denver?", "In Denver?", "Denver?", "Now for Denver?", "And in Denver?", "What about Denver?"],
)
async def test_an_attribute_only_follow_up_keeps_the_earlier_metric(question: str) -> None:
    chat = harness.Chat(rewrite="How many big spenders in Denver?", history=[_SEATTLE])
    assert await chat.count(question) == harness.BIG_SPENDERS_IN_DENVER


@pytest.mark.parametrize("question", ["Big spenders?", "And big spenders?"])
async def test_a_metric_only_follow_up_keeps_the_earlier_member_filter(question: str) -> None:
    chat = harness.Chat(rewrite="How many big spenders in Denver?", history=[_DENVER])
    assert await chat.count(question) == harness.BIG_SPENDERS_IN_DENVER


@pytest.mark.parametrize(
    ("question", "count"),
    [
        ("How many customers in Denver?", harness.ALL_IN_DENVER),
        ("How many big spenders in Denver?", harness.BIG_SPENDERS_IN_DENVER),
        ("Now how many big spenders in Denver?", harness.BIG_SPENDERS_IN_DENVER),
        ("How many big spenders?", harness.BIG_SPENDERS),
        ("Big spenders in Denver?", harness.BIG_SPENDERS_IN_DENVER),
        ("Customers in Denver?", harness.ALL_IN_DENVER),
    ],
)
async def test_a_self_contained_question_in_a_chat_answers_as_asked(question: str, count: int) -> None:
    # The classifier's rewrite is wrong for these (it adds Seattle); answering as asked is the earlier fix.
    chat = harness.Chat(rewrite="How many big spenders in Seattle?", history=[_SEATTLE])
    assert await chat.count(question) == count


@pytest.mark.parametrize(
    ("question", "elliptical", "count"),
    [
        ("In Denver?", True, harness.ALL_IN_DENVER),
        ("How many in Denver?", True, harness.ALL_IN_DENVER),
        ("Big spenders?", True, harness.BIG_SPENDERS),
        ("How many big spenders?", False, harness.BIG_SPENDERS),
        ("How many big spenders in Seattle?", False, harness.BIG_SPENDERS_IN_SEATTLE),
        ("Big spenders in Denver?", False, harness.BIG_SPENDERS_IN_DENVER),
        ("Customers in Denver?", False, harness.ALL_IN_DENVER),
        ("Big spenders by city?", False, harness.BIG_SPENDERS),
    ],
)
async def test_the_matcher_marks_only_a_follow_up_fragment(question: str, elliptical: bool, count: int) -> None:
    shaped = await SpacyMatcher().match(question, harness.definitions(), harness.RESOLVER, "en")
    assert isinstance(shaped, ResolvedCall) and shaped.elliptical is elliptical
    assert await harness.count_or_decline(question) == count


async def test_a_threshold_question_answers_the_customers_over_that_amount() -> None:
    # "Spent over 50?" is a complete threshold question, not a cutoff needing the earlier turn:
    # the grammar reads "over 50" as total_amount > 50, so it answers customers 1, 2, 3 (150, 150, 99).
    assert await harness.count_or_decline("Spent over 50?") == 3


def _big_spenders(**changes) -> ResolvedCall:
    (definition,) = harness.definitions()
    assert definition.fragment is not None and definition.member_space is not None
    call = ResolvedCall(space=definition.member_space, conditions=(Condition(definition.fragment),))
    return replace(call, **changes)


@pytest.mark.parametrize(
    ("call", "names_member", "expected"),
    [
        (_big_spenders(), False, True),
        (_big_spenders(conditions=(Condition(harness.definitions()[0].fragment, {"min_total": 50}),)), False, True),
        (_big_spenders(), True, False),
        (_big_spenders(read=Read.COUNT), False, False),
        (_big_spenders(group_by="city", read=Read.COUNT), False, False),
    ],
    ids=["bare-metric", "metric-with-a-cutoff", "names-the-member", "a-count", "a-breakdown"],
)
def test_the_follow_up_rule(call: ResolvedCall, names_member: bool, expected: bool) -> None:
    assert needs_earlier_turn(call, names_member=names_member) is expected
