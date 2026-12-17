# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One set of level words shared by several value segments: the value's class chooses the segment.

The fictional catalog has three affinity segments, one per kind of value: ``genre_affinity`` (class
``genre``), ``topic_affinity`` (class ``topic``) and ``channel_affinity`` (class ``channel``). Each takes an
``entity`` value and declares the same presets ("love", "like", "interested in"). Each is described by a
synonym naming its kind ("genre fans", "topic fans", "channel fans"; the tagger does not read "genre" there as a
noun); the genre segment also by "drama fans".

"Harbor" is both a genre and a topic. "Drama" is a genre, and also a value of ``venue``, a class no segment takes.

* "interested in drama": only the genre segment takes a drama, so it is that segment at the preset's level,
  whichever segment was registered first, even though the genre segment's own words include "drama".
* "interested in harbor": two segments take it and nothing says which: decline, never the first registered.
* "interested in genre harbor": the word "genre" names exactly one of them, so it is that one, at the preset's
  level, in ONE condition; "genre" never starts a second condition over the same value.
* "interested in topic drama": the word names a segment whose class does not hold the value: decline.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.llm import IntentGrounder, MetricCatalog, ProposedIntent
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.value_index import build_resolver

from .test_preset_binding import _LEVELS, _SPACE

pytestmark = pytest.mark.unit

_VALUES = {
    "genre": {"Harbor", "Drama", "Western"},
    "topic": {"Harbor", "Cooking", "Gardening"},
    "channel": {"Northwind"},
    "venue": {"Drama"},
}


def _affinity(name: str, cls: str) -> FragmentMetric:
    alias = f"a_{name}"
    return FragmentMetric(
        name=name,
        joins=(Join(name, alias, (), Relationship.ONE_TO_MANY),),
        filters=(
            Filter(f"{alias}.entity", Op.EQ, param="entity"),
            Filter(f"{alias}.minScore", Op.GT, param="minScore"),
        ),
        parameters={
            "entity": MetricParameter("entity", ParamType.ENTITY, entity_class=cls),
            "minScore": MetricParameter("minScore", ParamType.NUMBER, default="0.5", minimum=0, maximum=1),
        },
        presets={p: {"minScore": v} for p, v in _LEVELS.items()},
    )


_SEGMENTS = (
    ("genre_affinity", "genre", ["genre fans", "drama fans"]),
    ("topic_affinity", "topic", ["topic fans"]),
    ("channel_affinity", "channel", ["channel fans"]),
)


def _definitions(order: int, *, kind_triggers: bool = False) -> list[MetricDefinition]:
    segments = list(_SEGMENTS)
    segments = segments[order:] + segments[:order]  # each segment registered first once
    return [
        MetricDefinition(
            metric_id=name,
            name=name,
            synonyms=syn,
            fragment=_affinity(name, cls),
            member_space=_SPACE,
            description="Customers by their affinity score.",
            triggers=[cls] if kind_triggers else [],
        )
        for name, cls, syn in segments
    ]


# The trace's reason for a value two segments take: the value, each class and its segment, and why it declines.
_AMBIGUOUS = "'harbor' names a genre (genre_affinity) and a topic (topic_affinity); the question does not say which"

_ORDERS = pytest.mark.parametrize("order", [0, 1, 2], ids=["genre-first", "topic-first", "channel-first"])


def _spacy(question: str, order: int) -> object:
    return SpacyMatcher().match_sync(question, _definitions(order), build_resolver(_VALUES), "en")


def _conds(r: object) -> list[tuple[str, dict]]:
    assert isinstance(r, ResolvedCall), r
    return [(c.metric.name, dict(c.params)) for c in r.conditions]


@_ORDERS
@pytest.mark.parametrize(
    "question,expected",
    [
        ("How many customers are interested in drama?", ("genre_affinity", "Drama", "0.6")),
        ("How many customers love cooking?", ("topic_affinity", "Cooking", "0.8")),
        ("How many customers like northwind?", ("channel_affinity", "Northwind", "0.5")),
        ("How many customers are interested in genre harbor?", ("genre_affinity", "Harbor", "0.6")),
        ("How many customers are interested in topic harbor?", ("topic_affinity", "Harbor", "0.6")),
    ],
)
def test_a_shared_preset_binds_the_segment_whose_class_holds_the_value(
    question: str, expected: tuple[str, str, str], order: int
) -> None:
    name, value, level = expected
    assert _conds(_spacy(question, order)) == [(name, {"minScore": level, "entity": value})]


@_ORDERS
@pytest.mark.parametrize(
    "question,why",
    [
        ("How many customers are interested in harbor?", _AMBIGUOUS),
        ("How many customers love harbor?", _AMBIGUOUS),
        # the word before the value names a segment whose class does not hold it
        ("How many customers are interested in topic drama?", "'topic_affinity' expects"),
        ("How many customers are interested in channel harbor?", "'channel_affinity' expects"),
    ],
)
def test_a_shared_preset_declines_a_value_no_single_segment_holds(question: str, why: str, order: int) -> None:
    r = _spacy(question, order)
    assert isinstance(r, MatchDecline), r
    assert why in r.reason  # never the first registered segment's class, whichever that is


@_ORDERS
def test_a_preset_carried_to_a_named_segment_is_never_dropped_for_another_segment(order: int) -> None:
    # "topic" is the topic segment's trigger here; the western after it is only a genre. Re-routing the value to the
    # genre segment would answer at its default level, dropping "interested in" and the word naming the topic segment.
    definitions = _definitions(order, kind_triggers=True)
    r = SpacyMatcher().match_sync("customers interested in topic western", definitions, build_resolver(_VALUES), "en")
    assert isinstance(r, MatchDecline), r


def _ground(question: str, conditions: list[dict]) -> object:
    catalog = MetricCatalog.from_definitions(_definitions(0))
    assert catalog is not None
    intent = ProposedIntent.model_validate({"conditions": conditions})
    return IntentGrounder(catalog, build_resolver(_VALUES), question).ground(intent)


def _cond(metric: str, value: str, preset: str | None = None) -> dict:
    return {"metric": metric, "params": {"entity": value}, **({"preset": preset} if preset else {})}


def test_the_grounder_answers_the_segment_whose_class_holds_the_value() -> None:
    r = _ground(
        "How many customers are interested in genre harbor?", [_cond("genre_affinity", "Harbor", "interested in")]
    )
    assert _conds(r) == [("genre_affinity", {"minScore": "0.6", "entity": "Harbor"})]


@pytest.mark.parametrize(
    "question,conditions",
    [
        # one value word bound in two conditions of different classes
        (
            "How many customers are interested in genre harbor?",
            [_cond("topic_affinity", "Harbor", "interested in"), _cond("genre_affinity", "Harbor")],
        ),
        (
            "How many customers like genre harbor?",
            [_cond("topic_affinity", "Harbor"), _cond("genre_affinity", "Harbor", "like")],
        ),
        (
            "How many customers like genre harbor?",
            [_cond("genre_affinity", "Harbor", "like"), _cond("topic_affinity", "Harbor")],
        ),
        (
            "How many genre harbor fans are there?",
            [_cond("topic_affinity", "Harbor"), _cond("genre_affinity", "Harbor")],
        ),
        # a value two segments hold, and nothing names either
        ("How many customers are interested in harbor?", [_cond("genre_affinity", "Harbor", "interested in")]),
        ("How many customers are interested in harbor?", [_cond("topic_affinity", "Harbor", "interested in")]),
        # the preset given to a segment whose class does not hold the value
        ("How many customers are interested in drama?", [_cond("topic_affinity", "Drama", "interested in")]),
        # the word before the value names the other segment
        ("How many customers are interested in genre harbor?", [_cond("topic_affinity", "Harbor", "interested in")]),
    ],
    ids=[
        "one-value-two-classes",
        "one-value-two-classes-default-first",
        "one-value-two-classes-preset-first",
        "one-value-two-classes-no-preset",
        "ambiguous-genre",
        "ambiguous-topic",
        "wrong-class",
        "named-other-segment",
    ],
)
def test_the_grounder_declines_a_reading_the_values_class_does_not_support(question: str, conditions: list) -> None:
    assert isinstance(_ground(question, conditions), MatchDecline)


@pytest.mark.parametrize(
    "question,conditions",
    [
        ("How many customers are interested in harbor?", [_cond("genre_affinity", "Harbor", "interested in")]),
        ("How many customers are interested in harbor?", [_cond("topic_affinity", "Harbor", "interested in")]),
        (
            "How many customers like harbor?",
            [_cond("topic_affinity", "Harbor"), _cond("genre_affinity", "Harbor", "like")],
        ),
        (
            "How many harbor fans are there?",
            [_cond("genre_affinity", "Harbor"), _cond("topic_affinity", "Harbor")],
        ),
    ],
    ids=["read-as-genre", "read-as-topic", "read-as-both", "read-as-both-no-preset"],
)
def test_the_grounder_states_the_ambiguity_of_a_value_two_segments_take(question: str, conditions: list) -> None:
    r = _ground(question, conditions)
    assert isinstance(r, MatchDecline), r
    assert r.reason == _AMBIGUOUS


def test_both_matchers_answer_a_value_a_synonym_word_beside_it_names() -> None:
    # The genre segment's class is ``style`` here: "genre" is no word of a class name, only of the genre segment's
    # name and synonyms ("genre fans"), and of no other segment's.
    definitions = [
        MetricDefinition(metric_id=n, name=n, synonyms=syn, fragment=_affinity(n, c), member_space=_SPACE)
        for n, c, syn in (("genre_affinity", "style", ["genre fans"]), ("topic_affinity", "topic", ["topic fans"]))
    ]
    catalog = MetricCatalog.from_definitions(definitions)
    assert catalog is not None
    values = build_resolver({"style": {"Harbor"}, "topic": {"Harbor"}})

    def ground(question: str) -> object:
        intent = ProposedIntent.model_validate({"conditions": [_cond("genre_affinity", "Harbor", "interested in")]})
        return IntentGrounder(catalog, values, question).ground(intent)

    assert _conds(ground("How many customers are interested in genre harbor?")) == [
        ("genre_affinity", {"minScore": "0.6", "entity": "Harbor"})
    ]
    assert isinstance(ground("How many customers are interested in harbor?"), MatchDecline)
    spacy = SpacyMatcher().match_sync("How many customers are interested in genre harbor?", definitions, values, "en")
    assert _conds(spacy) == [("genre_affinity", {"minScore": "0.6", "entity": "Harbor"})]
