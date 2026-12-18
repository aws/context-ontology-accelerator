# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A preset word binds to the condition it modifies, never to a segment the question does not name.

The catalog shares one set of level words ("love", "like", "interested in") across threshold-only segments
(``movie_fans``, ``podcast_fans``: a condition named by its synonym, a score threshold, no value) and a value-bearing
segment (``interest``: a topic and the same threshold). "customers who love reality" is the interest segment at the
"love" level; the preset alone must never add a movie-fan condition, whichever segment was registered first.
"""

from __future__ import annotations

import asyncio

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import source_from_record
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match
from coa_serve.tier1.matcher_catalog import MatcherView, matcher_view
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    MemberSpace,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.values import MappingValueResolver

pytestmark = pytest.mark.unit

_LEVELS = {"love": "0.8", "like": "0.5", "interested in": "0.6", "obsessed with": "0.95"}
_TOPICS = ("reality", "travel", "cooking")
_SPACE = MemberSpace(source_table="customers", member_key="m.member", subject=("customers",))


def _fans(name: str) -> FragmentMetric:
    """A threshold-only segment as the catalog view gives it: its name is the condition, its score the threshold."""
    return FragmentMetric(
        name=name,
        filters=(Filter("m.minScore", Op.GT, param="minScore"),),
        parameters={"minScore": MetricParameter("minScore", ParamType.NUMBER, default="0.5", minimum=0, maximum=1)},
        presets={p: {"minScore": v} for p, v in _LEVELS.items()},
    )


def _valued(name: str, cls: str = "topic") -> FragmentMetric:
    """A value-bearing segment: a topic the question names, and the same threshold."""
    alias = f"h_{name}"
    return FragmentMetric(
        name=name,
        joins=(Join(name, alias, (), Relationship.ONE_TO_MANY),),
        filters=(Filter(f"{alias}.topic", Op.EQ, param="topic"), Filter(f"{alias}.minScore", Op.GT, param="minScore")),
        parameters={
            "topic": MetricParameter("topic", ParamType.ENTITY, entity_class=cls),
            "minScore": MetricParameter("minScore", ParamType.NUMBER, default="0.5", minimum=0, maximum=1),
        },
        presets={p: {"minScore": v} for p, v in _LEVELS.items()},
    )


def _registry(
    fans_first: bool, *, extra: tuple[FragmentMetric, ...] = (), movie_triggers: tuple[str, ...] = ()
) -> MetricRegistry:
    reg = MetricRegistry(_SPACE, MappingValueResolver(dict.fromkeys(_TOPICS, "topic"), {}))
    fans = [(_fans("movie_fans"), ("movie fans", *movie_triggers)), (_fans("podcast_fans"), ("podcast fans",))]
    valued = [(_valued("interest"), ()), *((m, ()) for m in extra)]
    for metric, triggers in (*fans, *valued) if fans_first else (*valued, *fans):
        reg.add(metric, triggers=triggers)
    return reg


_ORDERS = pytest.mark.parametrize("fans_first", [True, False], ids=["fans-registered-first", "value-registered-first"])


def _got(question: str, reg: MetricRegistry) -> list[tuple[str, dict]]:
    r = match(question, reg)
    assert isinstance(r, ResolvedCall), r
    return [(c.metric.name, dict(c.params)) for c in r.conditions]


def _declines(question: str, reg: MetricRegistry) -> str:
    r = match(question, reg)
    assert isinstance(r, MatchDecline), r
    return r.reason


@_ORDERS
def test_a_preset_before_a_value_binds_the_value_segment_and_adds_no_unnamed_segment(fans_first: bool) -> None:
    assert _got("How many customers love reality?", _registry(fans_first)) == [
        ("interest", {"minScore": "0.8", "topic": "reality"})
    ]


@_ORDERS
@pytest.mark.parametrize(
    "question,expected",
    [
        ("customers who love reality and like travel", [("reality", "0.8"), ("travel", "0.5")]),
        ("customers who like travel and love reality", [("travel", "0.5"), ("reality", "0.8")]),
    ],
)
def test_each_value_gets_its_own_preset_in_either_order(
    fans_first: bool, question: str, expected: list[tuple[str, str]]
) -> None:
    got = _got(question, _registry(fans_first))
    assert got == [("interest", {"minScore": level, "topic": topic}) for topic, level in expected]


@_ORDERS
def test_a_preset_two_value_segments_could_take_declines(fans_first: bool) -> None:
    # Two segments take a topic at the same levels: "love travel" does not say which one it is.
    reg = _registry(fans_first, extra=(_valued("reading_interest"),))
    assert "preset" in _declines("customers who love travel", reg)


@_ORDERS
@pytest.mark.parametrize("question", ["how many customers love?", "customers who love it"])
def test_a_preset_that_modifies_nothing_named_declines(fans_first: bool, question: str) -> None:
    _declines(question, _registry(fans_first))


@_ORDERS
def test_a_named_segment_and_a_preset_of_the_value_segment_are_both_conditions(fans_first: bool) -> None:
    assert _got("movie fans interested in travel", _registry(fans_first)) == [
        ("movie_fans", {}),
        ("interest", {"minScore": "0.6", "topic": "travel"}),
    ]


@_ORDERS
def test_a_threshold_only_segment_named_by_its_synonym_answers_alone(fans_first: bool) -> None:
    assert _got("how many movie fans are there", _registry(fans_first)) == [("movie_fans", {})]


@_ORDERS
def test_a_preset_right_before_a_segment_name_sets_that_segments_level(fans_first: bool) -> None:
    assert _got("how many customers love podcast fans", _registry(fans_first)) == [
        ("podcast_fans", {"minScore": "0.8"})
    ]


@_ORDERS
def test_a_word_that_is_one_segments_trigger_and_another_segments_preset_declines(fans_first: bool) -> None:
    # "love" names movie_fans (its trigger) and grades interest (its preset): two readings, nothing picks one.
    _declines("customers who love travel", _registry(fans_first, movie_triggers=("love",)))


@_ORDERS
@pytest.mark.parametrize(
    "question",
    [
        "customers who love reality, travel and cooking",  # does "love" reach travel and cooking?
        "customers who love reality, travel",
        "customers who love it and like travel",  # "love" reaches no value of its own
    ],
)
def test_a_level_word_whose_reach_over_a_list_is_unclear_declines(fans_first: bool, question: str) -> None:
    _declines(question, _registry(fans_first))


@_ORDERS
def test_a_level_word_after_a_list_grades_only_its_own_value(fans_first: bool) -> None:
    assert _got("customers who love reality and like travel", _registry(fans_first)) == [
        ("interest", {"minScore": "0.8", "topic": "reality"}),
        ("interest", {"minScore": "0.5", "topic": "travel"}),
    ]


# --- the same question through the governed catalog view ------------------------------------------------------------

_CH = "https://example.test/media#"
_NS = "N1"


def _sparql(text: str) -> dict:
    return {"sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": text}}


def _view(value_segment: str) -> MatcherView:
    """Two threshold-only segments and a value-bearing one, sharing the level words; names fix the order."""
    cat = Catalog()
    cat.register_source(_NS, source_from_record({"sourceId": "g", "sourceSubType": "RDF_SPARQL"}))
    cat.create_dataset(
        _NS,
        {
            "name": "customers",
            "source": {"dataSourceId": "g", "graphClass": _CH + "Customer"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    identity = {"kind": "RDF_IRI", "class": _CH + "Customer", "memberVariable": "member"}
    cat.create_entity(_NS, {"name": "customer", "identity": identity, "dimensions": []}, entity_id="customer")
    score = {"name": "minScore", "type": "number", "minimum": "0", "maximum": "1", "default": "0.5", "operator": ">"}
    presets = {p: {"minScore": float(v)} for p, v in _LEVELS.items()}
    for name, synonym in (("movie_fans", "movie fans"), ("podcast_fans", "podcast fans")):
        segment = {
            "name": name,
            "parameters": [score],
            "absence": "no_row_or_edge",
            "scope": {"entityId": "customer"},
            "body": _sparql(f"?member <{_CH}{name}Score> ?s . FILTER(?s > ?minScore)"),
            "matching": {"synonyms": [synonym]},
            "presets": presets,
        }
        cat.create_segment(_NS, segment)
    topic = {"name": "topic", "type": "entity", "entityClass": _CH + "Topic"}
    body = f"?member <{_CH}hasInterest> ?a . ?a <{_CH}topic> ?topic . ?a <{_CH}score> ?s . FILTER(?s > ?minScore)"
    cat.create_segment(
        _NS,
        {
            "name": value_segment,
            "parameters": [topic, score],
            "absence": "no_row_or_edge",
            "scope": {"entityId": "customer"},
            "body": _sparql(body),
            "presets": presets,
        },
    )
    view = matcher_view(cat, _NS, "customer", {value_segment: [(_CH + t, t) for t in _TOPICS]})
    assert view is not None
    return view


@pytest.mark.parametrize("value_segment", ["interest", "watch_topic"], ids=["sorts-first", "sorts-last"])
def test_the_governed_view_binds_love_reality_to_the_value_segment_only(value_segment: str) -> None:
    view = _view(value_segment)
    shaped = asyncio.run(SpacyMatcher().match("How many customers love reality?", view.definitions, view.values, "en"))
    assert isinstance(shaped, ResolvedCall), shaped
    assert [(c.metric.name, str(c.params.get("minScore"))) for c in shaped.conditions] == [(value_segment, "0.8")]


def _shared_trigger_registry(interest_first: bool) -> MetricRegistry:
    """Two segments take a topic through the shared trigger "follow"; only the second also says "read about"."""
    reg = MetricRegistry(_SPACE, MappingValueResolver(dict.fromkeys(_TOPICS, "topic"), {}))
    pairs = [(_valued("interest"), ("follow",)), (_valued("reading_interest"), ("follow", "read about"))]
    for metric, triggers in pairs if interest_first else pairs[::-1]:
        reg.add(metric, triggers=triggers)
    return reg


@pytest.mark.parametrize("interest_first", [True, False])
def test_a_shared_trigger_two_segments_take_the_value_through_declines(interest_first: bool) -> None:
    _declines("customers who follow travel", _shared_trigger_registry(interest_first))


@pytest.mark.parametrize("interest_first", [True, False])
def test_a_trigger_only_one_segment_declares_still_answers(interest_first: bool) -> None:
    got = _got("customers who read about travel", _shared_trigger_registry(interest_first))
    assert got == [("reading_interest", {"topic": "travel"})]
