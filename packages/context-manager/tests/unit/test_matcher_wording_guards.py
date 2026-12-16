# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The deterministic matcher declines wording that changes the fact, and never drops it.

Each sentence here composed a confident query while the word that changed its meaning was
skipped as filler (hedges, aspect, negative quantifiers, "outside", "other than", "and/or", a
slash, signed or percent numbers, reversed ranges, a year after a fact). The contract: such a
question declines, and a decline that Tier 1 cannot read at all is final so no other mode
guesses instead. Pulsefit-style fixtures: members, workouts (a join), a studio city on it.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.cascade import CascadeMatcher
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Polarity,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.value_index import build_resolver

pytestmark = pytest.mark.unit

_SPACE = MemberSpace(
    source_table="members",
    member_key="m.id",
    dimensions={
        "country": "m.country",
        "signup_year": "m.signup_year",
        "age": "m.age",
        "studio_city": "w.studio_city",
    },
    dimension_joins={
        "studio_city": Join("workouts", "w", (JoinOn("w.member_id", "m.id"),), Relationship.ONE_TO_MANY),
    },
    subject=("members", "member"),
    numeric=("age",),
)
_DOES_ACTIVITY = FragmentMetric(
    name="does_activity",
    joins=(Join("workouts", "wa", (JoinOn("wa.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("wa.activity", Op.EQ, param="activity"),),
    parameters={"activity": MetricParameter("activity", ParamType.ENTITY, entity_class="activity")},
    presets={"does": {}},
)
_VALUES = build_resolver(
    {
        "activity": {"yoga", "running", "strength"},
        "studio_city": {"london", "nyc"},
        "country": {"us", "uk"},
        "signup_year": {"2022", "2021"},
    }
)


def _registry() -> MetricRegistry:
    registry = MetricRegistry(_SPACE, _VALUES)
    registry.add(_DOES_ACTIVITY, triggers=("does", "do", "did", "doing"))
    return registry


def _final_decline(sentence: str) -> None:
    result = match(sentence, _registry())
    assert isinstance(result, MatchDecline), f"{sentence!r} composed a call it cannot support: {result}"
    assert result.final, f"{sentence!r} declined but not finally: {result.reason}"


@pytest.mark.parametrize(
    "sentence",
    [
        "how many members hardly do yoga",
        "members who barely do yoga",
        "members who rarely do yoga",
        "members who seldom do yoga",
        "members who stopped doing yoga",
        "members who used to do yoga",
        "members who might do yoga",
        "members who want to do yoga",
        "members who fail to do yoga",
        "members who have yet to do yoga",
        "nobody who does yoga",
        "members who do yoga nowhere",
        "members outside the us",
        "members who do yoga apart from london",
        "members who do yoga other than london",
        "members who do not just yoga",
    ],
)
def test_hedge_aspect_and_negative_quantifier_words_decline_finally(sentence: str) -> None:
    _final_decline(sentence)


@pytest.mark.parametrize(
    "sentence",
    [
        "members who do yoga and/or running",
        "members who do running/strength training",
        "members who do yoga / running",
    ],
)
def test_a_slash_or_and_or_between_values_declines_finally(sentence: str) -> None:
    _final_decline(sentence)


@pytest.mark.parametrize(
    "sentence",
    [
        "members aged 30 to 20",
        "members aged over -5",
        "members aged over 40%",
    ],
)
def test_reversed_range_signed_or_percent_number_declines_finally(sentence: str) -> None:
    _final_decline(sentence)


def test_a_year_after_a_fact_is_not_bound_as_the_members_signup_year() -> None:
    _final_decline("members who did yoga in 2022")


def test_a_year_after_an_attribute_verb_still_binds_the_signup_year() -> None:
    result = match("members who do yoga and signed up in 2022", _registry())
    assert not (isinstance(result, MatchDecline) and result.final)


def test_a_negated_fact_keeps_its_own_row_qualifier_inside_the_negation() -> None:
    result = match("members who never did yoga in london", _registry())
    assert isinstance(result, ResolvedCall), result
    (cond,) = result.conditions
    assert cond.polarity is Polarity.EXCLUDE
    assert cond.params == {"activity": "yoga"}
    assert {f.column for f in cond.metric.filters} == {"wa.activity", "wa.studio_city"}
    assert [f.value for f in cond.metric.filters if f.column == "wa.studio_city"] == ["london"]


def test_a_plain_fact_question_still_composes() -> None:
    assert isinstance(match("members who do yoga", _registry()), ResolvedCall)


@pytest.mark.parametrize(
    "sentence",
    [
        "could you tell me how many members do yoga",
        "I want to know how many members do yoga",
        "would you tell me how many members do yoga",
    ],
)
def test_a_polite_request_about_a_fact_still_composes(sentence: str) -> None:
    # "could", "would", "want" open a request frame here; the same words in a hypothesis decline.
    assert isinstance(match(sentence, _registry()), ResolvedCall)


_AFFINITY = FragmentMetric(
    name="app_affinity",
    filters=(Filter("x.score", Op.GT, param="threshold"),),
    parameters={
        "app": MetricParameter("app", ParamType.ENTITY, entity_class="app"),
        "threshold": MetricParameter("threshold", ParamType.NUMBER, default=0.5),
    },
    presets={"heavy": {"threshold": 0.8}},
)


def _affinity_registry() -> MetricRegistry:
    registry = MetricRegistry(_SPACE, build_resolver({"app": {"netflix", "hulu"}}))
    registry.add(_AFFINITY, triggers=("use",))
    return registry


@pytest.mark.parametrize("sentence", ["members who use Netflix heavily", "members who heavily use Netflix"])
def test_a_qualifier_that_would_leave_a_threshold_at_its_default_declines_finally(sentence: str) -> None:
    result = match(sentence, _affinity_registry())
    assert isinstance(result, MatchDecline) and result.final, result


@pytest.mark.parametrize(
    "sentence",
    ["members who use Netflix with a score above 0.7", "members with a Netflix score over 0.9"],
)
def test_a_range_on_a_threshold_a_metric_has_is_left_to_the_model_to_read(sentence: str) -> None:
    # The metric has a number parameter and a number follows the comparison word: the model mode may read the
    # threshold (its grounder checks the comparison, the number and its quote), so this decline is not final.
    result = match(sentence, _affinity_registry())
    assert isinstance(result, MatchDecline) and not result.final, result


@pytest.mark.parametrize("sentence", ["members who use Netflix above the rest", "members who use Netflix over time"])
def test_a_range_word_with_no_number_after_it_stays_final(sentence: str) -> None:
    result = match(sentence, _affinity_registry())
    assert isinstance(result, MatchDecline) and result.final, result


def test_at_least_is_a_comparison_phrase_not_a_ranking_word() -> None:
    result = match("members who have seen at least one Netflix ad", _affinity_registry())
    assert isinstance(result, MatchDecline) and not result.final, result


async def test_a_final_spacy_decline_never_reaches_the_model() -> None:
    fallback = _CountingFallback()
    matcher = CascadeMatcher(SpacyMatcher(), fallback)
    definitions = [
        MetricDefinition(
            metric_id="does_activity",
            name="does_activity",
            synonyms=["do", "does"],
            fragment=_DOES_ACTIVITY,
            member_space=_SPACE,
        )  # fmt: skip
    ]
    for sentence in ("members who barely do yoga", "how many members do yoga the most"):
        result = await matcher.match(sentence, definitions, _VALUES, "en")
        assert isinstance(result, MatchDecline) and result.final, sentence
    assert fallback.calls == 0


class _CountingFallback:
    """A model mode that must never be asked: it counts calls and declines."""

    def __init__(self) -> None:
        self.calls = 0

    async def match(self, question, definitions, values, language):
        self.calls += 1
        return MatchDecline("fallback")


def test_a_positive_fact_keeps_its_row_qualifier_on_the_same_row() -> None:
    result = match("members who did yoga in london", _registry())
    assert isinstance(result, ResolvedCall), result
    (cond,) = result.conditions
    assert cond.polarity is Polarity.INCLUDE
    assert cond.params == {"activity": "yoga"}
    assert {f.column for f in cond.metric.filters} == {"wa.activity", "wa.studio_city"}


@pytest.mark.parametrize("sentence", ["members who do yoga the most", "members who do yoga the least"])
def test_superlative_ranking_words_decline_finally(sentence: str) -> None:
    _final_decline(sentence)


@pytest.mark.parametrize(
    "sentence",
    ["how many members over 40 do yoga", "members who do yoga over 40", "members who do yoga before 2022"],
)
def test_a_range_the_matcher_cannot_bind_is_a_final_decline(sentence: str) -> None:
    _final_decline(sentence)


@pytest.mark.parametrize(
    "sentence", ["members who still do yoga", "members who do yoga mostly", "members who do yoga regularly"]
)
def test_an_adverb_that_grades_the_fact_declines_instead_of_being_dropped(sentence: str) -> None:
    result = match(sentence, _registry())
    assert isinstance(result, MatchDecline), f"{sentence!r} silently dropped its adverb: {result}"


def test_a_request_adverb_before_the_ask_still_answers() -> None:
    # "just" opens a request ("just GIVE me"): it grades nothing, so the question still answers.
    assert isinstance(match("just give me how many members do yoga", _registry()), ResolvedCall)


# --- a word that is a catalog value is a value, not wording ------------------------------------

_VALUE_SPACE = MemberSpace(
    source_table="members",
    member_key="m.id",
    dimensions={"plan": "m.plan", "studio_city": "w.studio_city"},
    dimension_joins={
        "studio_city": Join("workouts", "w", (JoinOn("w.member_id", "m.id"),), Relationship.ONE_TO_MANY),
    },
    subject=("members", "member"),
)
_VALUE_WORDS = build_resolver(
    {
        "activity": {"yoga", "outside sales", "hardly ever"},
        "plan": {"monthly", "weekly", "daily"},
        "studio_city": {"london", "outside", "start"},
    }
)


def _value_word_registry() -> MetricRegistry:
    registry = MetricRegistry(_VALUE_SPACE, _VALUE_WORDS)
    registry.add(_DOES_ACTIVITY, triggers=("does", "do", "did", "doing"))
    return registry


@pytest.mark.parametrize(
    "sentence",
    [
        "members on the monthly plan",
        "members who do yoga and are on the weekly plan",
        "members who do yoga in outside",
        "members who do yoga in start",
        "members who do outside sales",
        "members who do hardly ever",
    ],
)
def test_wording_that_is_a_catalog_value_binds_as_the_value(sentence: str) -> None:
    result = match(sentence, _value_word_registry())
    assert isinstance(result, ResolvedCall), f"{sentence!r}: {result}"


def test_the_same_word_outside_a_value_still_declines() -> None:
    _final_decline("members outside the us")


def test_open_class_verbs_are_not_in_the_unread_wording_list() -> None:
    from coa_serve.tier1 import lexicon

    words = {w for phrase in lexicon.load("en").unread_wording for w in phrase}
    assert not words & {"start", "stop", "quit", "want"}
    # "once" scopes the fact before ANY verb ("once subscribed"), so a structural rule reads it, not a verb list.
    assert not [phrase for phrase in lexicon.load("en").unread_wording if phrase[0] == "once" and len(phrase) > 1]


@pytest.mark.parametrize("word", ["daily", "weekly", "monthly"])
def test_a_frequency_word_before_the_fact_declines_unless_it_is_a_catalog_value(word: str) -> None:
    _final_decline(f"members who {word} do yoga")
    _final_decline(f"members who do yoga {word}")
    # Where the catalog has it as a plan name it is that value (see test_wording_that_is_a_catalog_value_binds...).
    assert isinstance(match(f"members on the {word} plan", _value_word_registry()), ResolvedCall)


@pytest.mark.parametrize(
    "sentence",
    [
        "members who once subscribed to yoga",
        "members who once did yoga",
        "members who once owned yoga mats",
        "members who once lived in london",
        "members who once watched yoga",
    ],
)
def test_once_before_a_verb_scopes_the_fact_in_time_and_declines_finally(sentence: str) -> None:
    _final_decline(sentence)


@pytest.mark.parametrize("sentence", ["members who do yoga at least once", "members who do yoga once a week"])
def test_once_that_does_not_open_a_verb_is_not_read_by_the_verb_rule(sentence: str) -> None:
    # Not answered either (no condition states a count), but never by the "formerly" rule.
    result = match(sentence, _registry())
    assert not (isinstance(result, MatchDecline) and "changes the fact" in result.reason and "once" in result.reason)


# --- adverbs that grade nothing ------------------------------------------------------------------


def test_a_sentence_final_adverb_after_a_copula_grades_nothing() -> None:
    assert isinstance(match("members that are into yoga online", _registry()), ResolvedCall)


@pytest.mark.parametrize(
    "adverb",
    ["regularly", "mostly", "still", "heavily", "constantly", "currently", "already", "monthly", "daily", "often"],
)
@pytest.mark.parametrize(
    "frame", ["members who are into yoga {}", "members {} into yoga", "members who are {} into yoga"]
)
def test_a_grading_adverb_after_a_copula_is_never_dropped(frame: str, adverb: str) -> None:
    # Grading, frequency, aspect and time adverbs say how much or how often: dropping one answers a broader question.
    sentence = frame.format(adverb)
    result = match(sentence, _registry())
    assert isinstance(result, MatchDecline), f"{sentence!r} answered with the adverb ignored: {result}"


def test_as_well_as_joins_two_values() -> None:
    result = match("members who do yoga as well as running", _registry())
    assert isinstance(result, ResolvedCall) and len(result.conditions) == 2


@pytest.mark.parametrize("sentence", ["members who are still into yoga", "members who do yoga well"])
def test_a_grading_adverb_next_to_a_predicate_still_declines(sentence: str) -> None:
    assert isinstance(match(sentence, _registry()), MatchDecline)


# --- aspect verbs that scope a fact ----------------------------------------------------------------


@pytest.mark.parametrize(
    "sentence",
    [
        "members who keep doing yoga",
        "members who continue to do yoga",
        "members who began doing yoga",
        "members who ceased doing yoga",
        "members who resumed doing yoga",
        "members who quit doing yoga",
        "members who started doing yoga",
    ],
)
def test_an_aspect_verb_with_a_verb_complement_declines_finally(sentence: str) -> None:
    _final_decline(sentence)


def test_a_percent_sign_after_a_number_declines_finally() -> None:
    _final_decline("members aged over 40 %")


def test_a_value_word_outside_a_value_position_still_declines() -> None:
    # "outside" is a stored city here, but "members OUTSIDE the us" is not a place name in value position.
    result = match("members outside the us", _value_word_registry())
    assert isinstance(result, MatchDecline) and result.final
