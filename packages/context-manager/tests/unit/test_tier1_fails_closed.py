# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 1 fails closed on what its lexicon can't read: no silent skip, and no model call without a reading check."""

from __future__ import annotations

import asyncio

import pytest
from coa_serve.tier1.matcher import MatchDecline, get_matcher
from coa_serve.tier1.matcher.llm.validation import GroundedMatcher
from coa_serve.tier1.matcher.spacy.matcher import match
from coa_serve.tier1.metric_types import ResolvedCall

from .test_blind_pulsefit import _registry
from .test_matcher_corpus import _registry as corpus_registry

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "question",
    [
        "how many soccermoms hardly interested in jazz",  # an adverb
        "soccermoms who might be interested in jazz",  # a modal auxiliary
        "soccermoms who stopped being interested in jazz",  # a verb before the trigger
        "soccermoms who used to be interested in jazz",
        "nobody interested in jazz",  # an indefinite pronoun
        "how many soccermoms are fanatics about jazz",  # an adposition no list names
    ],
)
def test_a_word_the_lexicon_does_not_read_declines(question: str) -> None:
    assert isinstance(match(question, corpus_registry()), MatchDecline)


@pytest.mark.parametrize(
    "question,opposite",
    [
        ("members who signed off in 2020", "attr:signup_year"),
        ("members who signed out in 2020", "attr:signup_year"),
        ("members who gave up yoga", "does_activity"),
        ("members who gave away yoga", "does_activity"),
        ("members who followed up riley", "follows_coach"),
    ],
)
def test_a_particle_that_flips_the_fact_never_binds_the_plain_verb(question: str, opposite: str) -> None:
    # Negative cases (A answered each as the plain verb's fact): the particle is never skipped as filler.
    result = match(question, _registry())
    assert isinstance(result, MatchDecline), f"{question!r} must decline, never bind {opposite}"


@pytest.mark.parametrize(
    "question",
    [
        "how many soccermoms interested in jazz",
        "soccermoms who are interested in jazz",
        "show me soccermoms interested in jazz",
    ],
)
def test_words_the_lexicon_lists_still_answer(question: str) -> None:
    assert isinstance(match(question, corpus_registry()), ResolvedCall)


class _NeverCalled:
    name = "llm"

    async def match(self, *args: object) -> MatchDecline:
        raise AssertionError("the model was called")


async def test_the_llm_matcher_declines_before_any_model_call() -> None:
    decline = await GroundedMatcher(_NeverCalled()).match("how many soccermoms interested in jazz", [], None, "en")
    assert isinstance(decline, MatchDecline)
    assert "not in this release" in decline.reason


async def test_the_cascade_switch_answers_only_what_spacy_answers() -> None:
    class _Client:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"the model client was used: {name}")

    cascade = get_matcher("cascade", llm=_Client())
    decline = await GroundedMatcher(cascade.fallback).match("soccermoms who hardly like jazz", [], None, "en")
    assert isinstance(decline, MatchDecline)


# Each of these must decline: none may be answered.
_HOUSEHOLD_VALUES = {"streaming_app": {"Netflix", "Hulu"}, "state": {"Georgia", "None"}}


def _households(question: str) -> object:
    from coa_serve.tier1.matcher.spacy import SpacyMatcher
    from coa_serve.tier1.value_index import build_resolver

    from .tier1_test_stubs import _defs

    return asyncio.run(SpacyMatcher().match(question, _defs(), build_resolver(_HOUSEHOLD_VALUES), "en"))


@pytest.mark.parametrize(
    "question",
    [
        "households where none use Netflix",  # "none" is a stored state AND a negation: never the state
        "households in none where none of the members use Netflix",
        "households in none",
        "households in none that subscribe to Hulu",
    ],
)
def test_a_stored_value_that_is_a_negating_word_declines(question: str) -> None:
    assert isinstance(_households(question), MatchDecline), question


@pytest.mark.parametrize(
    "question",
    [
        "households that subscribe to Netflix every year",  # how often, not whether
        "households that use Netflix every year",
        "households in Georgia every year",
        "households that use Netflix in every year",
        "households in Georgia in every year",
    ],
)
def test_every_with_a_period_declines_households(question: str) -> None:
    assert isinstance(_households(question), MatchDecline), question


@pytest.mark.parametrize(
    "question",
    [
        "members who do yoga every year",
        "elite members every year",
        "members in london every year",
        "members who do yoga in london every year",
    ],
)
def test_every_with_a_period_declines(question: str) -> None:
    assert isinstance(match(question, _registry()), MatchDecline), question


def test_used_to_before_the_trigger_declines() -> None:
    # "USED to use Netflix": "used" shares the trigger's lemma, but it qualifies the fact as past.
    assert isinstance(_households("households that used to use Netflix"), MatchDecline)


# Re-review (10 Nov): more wordings A declined that must keep declining.
@pytest.mark.parametrize(
    "question",
    [
        "households that are used to Netflix",  # "used" matched the trigger "use" by its lemma; "to" is a preposition
        "households used to Netflix",
        "households that got used to Netflix",
        "households that used to using Netflix",
    ],
)
def test_a_trigger_read_by_its_lemma_before_a_preposition_declines(question: str) -> None:
    assert isinstance(_households(question), MatchDecline), question


@pytest.mark.parametrize(
    "question",
    [
        "every year, members who do yoga",
        "each year, members who do yoga",
        "members who do yoga in every year",  # third review: after "in" the parse makes "year" an argument
        "members on elite in every year",
        "members who follow alex in every year",
    ],
)
def test_a_fronted_period_declines(question: str) -> None:
    assert isinstance(match(question, _registry()), MatchDecline), question


# Fourth review (10 Nov): a period that is a whole concept of the catalog. "every" never means "some value of",
# and "each <period>" after the fact says how often, not "grouped by": the unread_wording safety list declines both.
def _period_registry(kind: str):
    from .test_matcher import _DOES, _fact, _reg, _space

    if kind == "year":
        return _reg(_space("plan", "year"), {"Premium": "plan", "2022": "year", "yoga": "activity"}, _DOES)
    if kind == "month":
        return _reg(_space("plan", "month"), {"Premium": "plan", "march": "month", "yoga": "activity"}, _DOES)
    return _reg(
        _space("plan"),
        {"Premium": "plan", "yoga": "activity", "w1": "week"},
        _DOES,
        _fact("active_week", "weeks", "wk", "week", "week"),
    )


@pytest.mark.parametrize(
    "question,kind",
    [
        ("members who do yoga every week", "week"),
        ("members who do yoga in every week", "week"),
        ("how many members every week", "week"),
        ("members who do yoga each year", "year"),
        ("members who do yoga each month", "month"),
    ],
)
def test_a_period_the_catalog_names_whole_still_declines(question: str, kind: str) -> None:
    assert isinstance(match(question, _period_registry(kind)), MatchDecline), question
