# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The model reading of a preset: the grounder confirms a preset belongs to the condition it modifies.

Same fictional catalog as test_preset_binding: threshold-only movie_fans / podcast_fans named by their
synonyms, and a value-bearing interest segment, all sharing the level words.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.llm import IntentGrounder, MetricCatalog, ProposedIntent
from coa_serve.tier1.metric_types import MetricDefinition, ResolvedCall
from coa_serve.tier1.value_index import build_resolver

from .test_preset_binding import _SPACE, _TOPICS, _fans, _valued

pytestmark = pytest.mark.unit


def _llm_ground(question: str, conditions: list[dict], movie_triggers: list[str] | None = None) -> object:
    definitions = [
        MetricDefinition(metric_id=m.name, name=m.name, synonyms=syn, triggers=trig, fragment=m, member_space=_SPACE)
        for m, syn, trig in (
            (_fans("movie_fans"), ["movie fans"], movie_triggers or []),
            (_fans("podcast_fans"), ["podcast fans"], []),
            (_valued("interest"), [], []),
        )
    ]
    catalog = MetricCatalog.from_definitions(definitions)
    assert catalog is not None
    intent = ProposedIntent.model_validate({"conditions": conditions})
    return IntentGrounder(catalog, build_resolver({"topic": set(_TOPICS)}), question).ground(intent)


def _topic(value: str, preset: str | None = None) -> dict:
    return {"metric": "interest", "params": {"topic": value}, **({"preset": preset} if preset else {})}


def _fan(name: str, preset: str | None = None) -> dict:
    return {"metric": name, **({"preset": preset} if preset else {})}


def _llm_got(question: str, conditions: list[dict]) -> list[tuple[str, dict]]:
    r = _llm_ground(question, conditions)
    assert isinstance(r, ResolvedCall), r
    return [(c.metric.name, dict(c.params)) for c in r.conditions]


@pytest.mark.parametrize(
    "conditions",
    [
        [_fan("movie_fans", "love"), _topic("reality", "love")],
        [_fan("movie_fans", "love"), _topic("reality")],
        [_fan("movie_fans"), _topic("reality", "love")],
    ],
    ids=["preset-read-twice", "preset-on-the-unnamed-segment", "unnamed-segment-at-its-default"],
)
def test_the_grounder_refuses_a_segment_the_question_does_not_name(conditions: list[dict]) -> None:
    assert isinstance(_llm_ground("How many customers love reality?", conditions), MatchDecline)


def test_the_grounder_answers_love_reality_with_the_value_segment_at_that_level() -> None:
    got = _llm_got("How many customers love reality?", [_topic("reality", "love")])
    assert got == [("interest", {"minScore": "0.8", "topic": "reality"})]


def test_the_grounder_keeps_each_values_own_preset_and_refuses_them_swapped() -> None:
    question = "customers who love reality and like travel"
    got = _llm_got(question, [_topic("reality", "love"), _topic("travel", "like")])
    assert got == [
        ("interest", {"minScore": "0.8", "topic": "reality"}),
        ("interest", {"minScore": "0.5", "topic": "travel"}),
    ]
    assert isinstance(_llm_ground(question, [_topic("reality", "like"), _topic("travel", "love")]), MatchDecline)


def test_the_grounder_gives_the_preset_to_the_value_not_to_the_named_segment_before_it() -> None:
    question = "movie fans interested in travel"
    got = _llm_got(question, [_fan("movie_fans"), _topic("travel", "interested in")])
    assert got == [("movie_fans", {}), ("interest", {"minScore": "0.6", "topic": "travel"})]
    assert isinstance(_llm_ground(question, [_fan("movie_fans", "interested in"), _topic("travel")]), MatchDecline)


def test_the_grounder_answers_a_threshold_only_segment_its_synonym_names() -> None:
    assert _llm_got("how many movie fans are there", [_fan("movie_fans")]) == [("movie_fans", {})]
    assert _llm_got("how many customers love podcast fans", [_fan("podcast_fans", "love")]) == [
        ("podcast_fans", {"minScore": "0.8"})
    ]


@pytest.mark.parametrize(
    "conditions",
    [
        [_fan("movie_fans"), _topic("travel")],
        [_fan("movie_fans"), _topic("travel", "love")],
        [_topic("travel", "love")],
    ],
    ids=["as-trigger", "as-trigger-and-preset", "as-preset"],
)
def test_the_grounder_declines_a_word_that_is_a_trigger_and_another_segments_preset(conditions: list[dict]) -> None:
    r = _llm_ground("customers who love travel", conditions, movie_triggers=["love"])
    assert isinstance(r, MatchDecline), r


def _score(value: float, quote: str, comparator: str) -> dict:
    return {"value": value, "quote": quote, "comparator": comparator}


@pytest.mark.parametrize(
    "question,conditions",
    [
        ("customers with a score of at least 0.9 for reality", [_topic("reality")]),
        ("customers who love reality with a score over 0.3", [_topic("reality", "love")]),
        ("customers who love reality and like travel over 0.3", [_topic("reality", "love"), _topic("travel", "like")]),
    ],
    ids=["number-dropped", "number-dropped-for-a-preset", "number-of-a-second-value-dropped"],
)
def test_the_grounder_declines_a_reading_that_leaves_a_stated_number_unused(question: str, conditions: list) -> None:
    assert isinstance(_llm_ground(question, conditions), MatchDecline)


def test_the_grounder_declines_a_preset_and_a_number_for_the_same_level() -> None:
    reading = [{**_topic("reality", "love"), "params": {"topic": "reality", "minScore": _score(0.3, "over 0.3", "gt")}}]
    assert isinstance(_llm_ground("customers who love reality with a score over 0.3", reading), MatchDecline)


def test_the_grounder_answers_a_stated_number_it_uses() -> None:
    reading = [{"metric": "interest", "params": {"topic": "reality", "minScore": _score(0.9, "over 0.9", "gt")}}]
    got = _llm_got("customers with a score over 0.9 for reality", reading)
    assert got == [("interest", {"minScore": 0.9, "topic": "reality"})]


def test_the_grounder_declines_a_level_word_with_another_between_it_and_its_value() -> None:
    assert isinstance(_llm_ground("customers who love it and like travel", [_topic("travel", "love")]), MatchDecline)


def _shared_ground(question: str, metric: str, interest_first: bool) -> object:
    pairs = [(_valued("interest"), ["follow"]), (_valued("reading_interest"), ["follow", "read about"])]
    definitions = [
        MetricDefinition(metric_id=m.name, name=m.name, triggers=trig, fragment=m, member_space=_SPACE)
        for m, trig in (pairs if interest_first else pairs[::-1])
    ]
    catalog = MetricCatalog.from_definitions(definitions)
    assert catalog is not None
    intent = ProposedIntent.model_validate({"conditions": [{"metric": metric, "params": {"topic": "travel"}}]})
    return IntentGrounder(catalog, build_resolver({"topic": set(_TOPICS)}), question).ground(intent)


@pytest.mark.parametrize("interest_first", [True, False])
@pytest.mark.parametrize("metric", ["interest", "reading_interest"])
def test_the_grounder_declines_one_of_two_segments_a_shared_trigger_leaves_open(
    metric: str, interest_first: bool
) -> None:
    assert isinstance(_shared_ground("customers who follow travel", metric, interest_first), MatchDecline)


@pytest.mark.parametrize("interest_first", [True, False])
def test_the_grounder_answers_the_segment_its_own_trigger_names(interest_first: bool) -> None:
    r = _shared_ground("customers who read about travel", "reading_interest", interest_first)
    assert isinstance(r, ResolvedCall), r
