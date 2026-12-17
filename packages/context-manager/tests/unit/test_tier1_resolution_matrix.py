# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A generic regression matrix for governed Tier 1: many kinds of segments and metrics, one fictional catalog.

Every fix to the matcher is checked against one catalog that has all the shapes a real one has (see
``tier1_matrix_fixtures``): four affinity segments of four value classes that share one preset vocabulary, fixed
conditions, member-field enums, a number threshold, a universe, a second entity reached by an incoming edge, an
individual, and governed metrics. A question goes through the real governed route (``GovernedTier1`` with
``execute: false``) and the composed EvaluateMetrics call is compared with the call it must be, or the question must be
declined. A correct decline beats a wrong answer; a wrong answer is the failure this matrix exists to find.

Each question runs under both registration orders (the catalog's definitions, metrics and entities in the opposite
order), so an order-dependent reading shows. A case that still fails for a known gap (``KNOWN_PRESET``) is marked
``xfail`` (strict: a fix shows as a failure here, so the mark is removed with it); every other failure is left failing.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cache
from typing import Any

import httpx
import pytest
from coa_serve.models import InvokeRequest
from coa_serve.tier1.governed_route import GovernedTier1
from coa_serve.tier1.matcher.cascade import CascadeMatcher
from coa_serve.tier1.matcher.llm import LLMMatcher, ProposedIntent
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.matcher_catalog import MatcherView
from coa_serve.trace import TraceCollector

from .metric_route_stub import route_client
from .tier1_matrix_fixtures import LEVELS, NS, iri, values_with_class_words, views

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

TOKEN = "Bearer caller-token"
API = "https://abc123def4.execute-api.us-east-1.amazonaws.com/prod/"


# --- what a call must be ---------------------------------------------------------------------------------------------


def seg(name: str, *, exclude: bool = False, **params: object) -> dict[str, Any]:
    """A call's segment entry."""
    entry: dict[str, Any] = {"segment": name, "params": params}
    return {**entry, "polarity": "exclude"} if exclude else entry


def _affinity(name: str, param: str, kind: str, local: str, level: str | float | None, exclude: bool) -> dict[str, Any]:
    params: dict[str, object] = {param: iri(kind, local)}
    if level is not None:
        params["minScore"] = LEVELS[level] if isinstance(level, str) else level
    return seg(name, exclude=exclude, **params)


def genre(local: str, level: str | float | None = None, *, exclude: bool = False) -> dict[str, Any]:
    """Class A (values declared with synonyms)."""
    return _affinity("genreInterest", "genre", "genre", local, level, exclude)


def topic(local: str, level: str | float | None = None, *, exclude: bool = False) -> dict[str, Any]:
    """Class B (values read from the graph)."""
    return _affinity("topicInterest", "topic", "topic", local, level, exclude)


def publisher(local: str, level: str | float | None = None, *, exclude: bool = False) -> dict[str, Any]:
    """Class C (values read, some with short labels)."""
    return _affinity("publisherInterest", "publisher", "publisher", local, level, exclude)


def hobby(local: str, level: str | float | None = None, *, exclude: bool = False) -> dict[str, Any]:
    """Class D (values read, reached through a second hop)."""
    return _affinity("hobbyInterest", "hobby", "hobby", local, level, exclude)


def market(value: str, *, exclude: bool = False) -> dict[str, Any]:
    """A member-field segment."""
    return seg("inMarket", exclude=exclude, market=value)


def plan(value: str, *, exclude: bool = False) -> dict[str, Any]:
    """A member-field segment."""
    return seg("onPlan", exclude=exclude, plan=value)


def fixed(name: str, *, exclude: bool = False) -> dict[str, Any]:
    """A fixed-condition segment: no value, thresholds at their defaults."""
    return seg(name, exclude=exclude)


EVERY = seg("everyMember")
WEEKEND, NIGHT = fixed("weekendReaders"), fixed("nightOwls")


def members(*segments: dict[str, Any]) -> dict[str, Any]:
    """A members read of the member entity."""
    return {"entity": "member", "segments": list(segments), "read": "members"}


def count(*segments: dict[str, Any]) -> dict[str, Any]:
    """A count of the member entity."""
    return {"entity": "member", "segments": list(segments), "read": "count"}


def measured(metric: str, *segments: dict[str, Any], by: str | None = None) -> dict[str, Any]:
    """A governed metric of the member entity, optionally per dimension."""
    out: dict[str, Any] = {"entity": "member", "segments": list(segments), "metrics": [metric]}
    return out | ({"groupBy": [{"field": f"members.{by}"}]} if by else {})


def per(by: str, *segments: dict[str, Any]) -> dict[str, Any]:
    """A member count per dimension."""
    return {
        "entity": "member",
        "segments": list(segments),
        "metrics": ["member_count"],
        "groupBy": [{"field": f"members.{by}"}],
    }


@dataclass(frozen=True)
class Decline:
    """The question must not be answered.

    ``why`` is a ``|``-separated list of words, one of which the reason must contain, and ``also`` words it must all
    contain, when the reason is part of the contract.
    """

    why: str = ""
    also: tuple[str, ...] = ()  # words the reason must also contain (a loose match, never a whole sentence)


@dataclass(frozen=True)
class Case:
    """One question and what it must give."""

    category: str
    name: str
    question: str
    expect: dict[str, Any] | Decline
    universe: bool = True  # whether the catalog declares a universe segment
    known: str | None = None  # a failure still being fixed elsewhere: ``KNOWN: <family>``
    variant: str = ""  # the catalog shape (``tier1_matrix_fixtures.VARIANTS``): the base catalog plus a collision

    @property
    def id(self) -> str:
        return f"{self.category}-{self.name}"


# --- the grid --------------------------------------------------------------------------------------------------------

CASES: list[Case] = []


def case(category: str, name: str, question: str, expect: dict[str, Any] | Decline, **kw: Any) -> None:
    CASES.append(Case(category, name, question, expect, **kw))


# Still failing: a value two classes claim, said with no level word ("Harbor", "with Harbor"), declines as an
# unrecognised term instead of naming the two classes, and a class word AFTER it ("Harbor genre", "Harbor as a genre")
# does not settle the class the way one before it does.
KNOWN_PRESET = "KNOWN: a value two classes claim, with no level word or the class word after it"
# A value two classes claim declines to Tier 2 and says so: the value and both classes (or their segments).
AMBIGUOUS = ("harbor", "genre", "topic")

# Reading words: the same condition asked for as a count, a list, a request.
for _name, _q, _read in [
    ("how-many", "how many members love Mystery", count),
    ("count-the", "count the members who love Mystery", count),
    ("number-of", "number of members who love Mystery", count),
    ("what-is-the-number-of", "what is the number of members who love Mystery", count),
    ("count-of", "count of members who love Mystery", count),
    ("list", "list the members who love Mystery", members),
    ("give-me", "give me members who love Mystery", members),
    ("show-me", "show me members who love Mystery", members),
    ("which", "which members love Mystery", members),
    ("who", "who loves Mystery", members),
    ("bare-members", "members who love Mystery", members),
]:
    case("read", _name, _q, _read(genre("Mystery", "love")))
case("read", "how-many-all", "how many members", count(EVERY))
case("read", "list-all", "list all members", members(EVERY))
case("read", "give-me-all", "give me members", members(EVERY))
case("read", "members-count", "members count", count(EVERY))
case("read", "how-many-there-are", "how many members are there", count(EVERY))

# Each affinity type with each preset word, and with none.
_AFFINITY: list[tuple[str, Any, str, str, str]] = [
    ("genre", genre, "Mystery", "Mystery", "declared with synonyms"),
    ("topic", topic, "Astronomy", "Astronomy", "read from the graph"),
    ("publisher", publisher, "QuarryHill", "Quarry Hill", "read, short labels"),
    ("hobby", hobby, "Kayaking", "Kayaking", "second hop"),
]
_SENTENCES = {
    "love": "members who love {v}",
    "like": "members who like {v}",
    "interested in": "members interested in {v}",
    "obsessed with": "members obsessed with {v}",
}
for _cls, _build, _local, _text, _ in _AFFINITY:
    for _word, _sentence in _SENTENCES.items():
        case("preset", f"{_cls}-{_word.replace(' ', '-')}", _sentence.format(v=_text), members(_build(_local, _word)))
case("no-preset", "genre-interest-in", "members with an interest in Mystery", members(genre("Mystery")))
case("no-preset", "topic-interest-in", "members with an interest in Astronomy", members(topic("Astronomy")))
case("no-preset", "publisher-interest-in", "members with an interest in Quarry Hill", members(publisher("QuarryHill")))
case("no-preset", "hobby-interest-in", "members with an interest in Kayaking", members(hobby("Kayaking")))
case("no-preset", "genre-own-name", "members with a genre interest of Mystery", members(genre("Mystery")))
case("no-preset", "topic-trigger", "members who follow Gardening", members(topic("Gardening")))
case("no-preset", "hobby-trigger", "members who enjoy Chess", members(hobby("Chess")))
case("no-preset", "publisher-trigger", "members who buy from Quarry Hill", members(publisher("QuarryHill")))

# A preset word's inflections.
case("inflection", "loves", "which member loves Chess", members(hobby("Chess", "love")))
case("inflection", "loved", "members that loved Gardening", members(topic("Gardening", "love")))
case("inflection", "liked", "members who liked Poetry", members(genre("Poetry", "like")))
case("inflection", "likes", "members who likes Poetry", members(genre("Poetry", "like")))
case(
    "inflection",
    "are-obsessed-with",
    "members who are obsessed with Mystery",
    members(genre("Mystery", "obsessed with")),
)
case("inflection", "plural-value", "how many members love mysteries", count(genre("Mystery", "love")))
case("inflection", "preset-before-members", "members love Mystery", members(genre("Mystery", "love")))

# A word describing the value's class before or after it.
case("class-word", "love-the-genre", "members who love the genre Mystery", members(genre("Mystery", "love")))
case("class-word", "love-topic", "members who love topic Gardening", members(topic("Gardening", "love")))
case(
    "class-word",
    "like-the-publisher",
    "members who like the publisher Quarry Hill",
    members(publisher("QuarryHill", "like")),
)
case("class-word", "love-the-hobby", "members who love the hobby Chess", members(hobby("Chess", "love")))
case(
    "class-word",
    "interested-in-genre",
    "members interested in genre Mystery",
    members(genre("Mystery", "interested in")),
)
case("class-word", "genre-interest-in", "members with genre interest in Mystery", members(genre("Mystery")))
case("class-word", "value-as-a-genre", "members who love Mystery as a genre", members(genre("Mystery", "love")))
case(
    "class-word", "value-then-class", "members interested in Mystery genre", members(genre("Mystery", "interested in"))
)
case("class-word", "like-topic-after", "members who like Gardening topic", members(topic("Gardening", "like")))
# A noun trigger ("genre interest") takes its value through a preposition that is part of the noun phrase.
case("class-word", "topic-interest-in", "members with topic interest in Gardening", members(topic("Gardening")))
case("class-word", "hobby-interest-in", "members with hobby interest in Chess", members(hobby("Chess")))
case(
    "class-word",
    "publisher-interest-in",
    "members with publisher interest in Quarry Hill",
    members(publisher("QuarryHill")),
)
case(
    "class-word",
    "interest-in-with-market",
    "members with genre interest in Mystery in Northland",
    members(genre("Mystery"), market("Northland")),
)
case(
    "class-word",
    "interest-in-two-classes",
    "members with genre interest in Romance and topic interest in Sailing",
    members(genre("Romance"), topic("Sailing")),
)
case("class-word", "interest-in-unknown-value", "members with genre interest in Mystry", Decline("resolves|unrecogn"))
case("class-word", "interest-in-another-class", "members with topic interest in Northland", Decline("market"))
case(
    "class-word",
    "level-class-word-publisher",
    "members obsessed with the publisher Quarry Hill",
    members(publisher("QuarryHill", "obsessed with")),
)
case("class-word", "level-class-word-hobby", "members who love hobby Chess", members(hobby("Chess", "love")))

# Two values of different types, each with its own preset, in both orders.
case(
    "two-types",
    "love-then-like",
    "members who love Mystery and like Chess",
    members(genre("Mystery", "love"), hobby("Chess", "like")),
)
case(
    "two-types",
    "like-then-love",
    "members who like Chess and love Mystery",
    members(hobby("Chess", "like"), genre("Mystery", "love")),
)
case(
    "two-types",
    "topic-publisher",
    "members who love Gardening and like Quarry Hill",
    members(topic("Gardening", "love"), publisher("QuarryHill", "like")),
)
case(
    "two-types",
    "publisher-topic",
    "members who like Quarry Hill and love Gardening",
    members(publisher("QuarryHill", "like"), topic("Gardening", "love")),
)
case(
    "two-types",
    "obsessed-interested",
    "members obsessed with Kayaking and interested in Poetry",
    members(hobby("Kayaking", "obsessed with"), genre("Poetry", "interested in")),
)
case(
    "two-types",
    "same-preset-twice",
    "members who love Mystery and love Chess",
    members(genre("Mystery", "love"), hobby("Chess", "love")),
)
case(
    "two-types",
    "as-well-as",
    "members who love Mystery as well as like Chess",
    members(genre("Mystery", "love"), hobby("Chess", "like")),
)
case(
    "two-types",
    "three-types",
    "members who love Mystery, like Poetry and are interested in Chess",
    members(genre("Mystery", "love"), genre("Poetry", "like"), hobby("Chess", "interested in")),
)
case(
    "two-types",
    "three-values",
    "members who love Mystery and love Chess and love Sailing",
    members(genre("Mystery", "love"), hobby("Chess", "love"), topic("Sailing", "love")),
)
case(
    "two-types",
    "with-attributes",
    "how many members love Mystery in Northland on Premium",
    count(genre("Mystery", "love"), market("Northland"), plan("Premium")),
)

# The same value type twice.
case(
    "same-type",
    "love-and-like",
    "members who love Gardening and like Sailing",
    members(topic("Gardening", "love"), topic("Sailing", "like")),
)
case(
    "same-type",
    "like-and-like",
    "members who like Gardening and like Sailing",
    members(topic("Gardening", "like"), topic("Sailing", "like")),
)
case(
    "same-type",
    "love-and-love",
    "members who love Gardening and love Sailing",
    members(topic("Gardening", "love"), topic("Sailing", "love")),
)
case(
    "same-type",
    "genres",
    "members who love Mystery and like Poetry",
    members(genre("Mystery", "love"), genre("Poetry", "like")),
)
case("same-type", "one-preset-two-values", "members who love Gardening and Sailing", Decline("intensity"))
case("same-type", "one-preset-three-values", "members who love Mystery and Romance and Poetry", Decline("intensity"))
case("same-type", "comma-list", "members who love Mystery, Romance", Decline("intensity"))
case("same-type", "or", "members who love Mystery or Romance", Decline())
case("same-type", "repeated-value", "members who love Mystery and Mystery", Decline())

# Negation and exclusion.
case("negation", "never", "members who never love Mystery", members(EVERY, genre("Mystery", "love", exclude=True)))
case("negation", "do-not", "members who do not love Mystery", members(EVERY, genre("Mystery", "love", exclude=True)))
case("negation", "dont", "members who don't love Mystery", members(EVERY, genre("Mystery", "love", exclude=True)))
case(
    "negation",
    "not-interested",
    "members who are not interested in Mystery",
    members(EVERY, genre("Mystery", "interested in", exclude=True)),
)
case(
    "negation",
    "but-never-like",
    "members who love Mystery but never like Poetry",
    members(genre("Mystery", "love"), genre("Poetry", "like", exclude=True)),
)
case("negation", "but-not-without-level", "members who love Mystery but not Romance", Decline("default|level"))
case("negation", "not-in-market", "members who are not in Southport", members(EVERY, market("Southport", exclude=True)))
case(
    "negation",
    "love-but-not-in-market",
    "members who love Mystery but not in Southport",
    members(genre("Mystery", "love"), market("Southport", exclude=True)),
)
case(
    "negation",
    "and-not-on-plan",
    "members who love Mystery and are not on Premium",
    members(genre("Mystery", "love"), plan("Premium", exclude=True)),
)
case("negation", "not-in-market-short", "members not in Northland", members(EVERY, market("Northland", exclude=True)))
case("negation", "not-fixed", "members who are not night owls", members(EVERY, fixed("nightOwls", exclude=True)))
case(
    "negation",
    "fixed-but-not-fixed",
    "members who are weekend readers but not night owls",
    members(WEEKEND, fixed("nightOwls", exclude=True)),
)
case(
    "negation",
    "arent-fixed",
    "members who aren't weekend readers",
    members(EVERY, fixed("weekendReaders", exclude=True)),
)
case("negation", "except-fixed", "members except night owls", members(EVERY, fixed("nightOwls", exclude=True)))
case(
    "negation",
    "exclusion-needs-a-universe",
    "members who never love Mystery",
    Decline("universe|include|composition"),
    universe=False,
)

# A named fixed condition with an interest, and fixed conditions alone.
case("fixed-segment", "fixed-alone", "how many weekend readers", count(WEEKEND))
case("fixed-segment", "fixed-synonym", "how many weekenders", count(WEEKEND))
case("fixed-segment", "fixed-other", "how many night owls", count(NIGHT))
case("fixed-segment", "fixed-members-who-are", "members who are night owls", members(NIGHT))
case(
    "fixed-segment",
    "fixed-and-interest",
    "weekend readers who love Mystery",
    members(WEEKEND, genre("Mystery", "love")),
)
case(
    "fixed-segment",
    "fixed-and-hobby-count",
    "how many weekend readers love Chess",
    count(WEEKEND, hobby("Chess", "love")),
)
case("fixed-segment", "fixed-and-market", "night owls in Northland", members(NIGHT, market("Northland")))
case(
    "fixed-segment",
    "fixed-market-interest",
    "weekend readers in Northland who love Mystery",
    members(WEEKEND, market("Northland"), genre("Mystery", "love")),
)
case("fixed-segment", "fixed-and-plan", "weekenders on Premium", members(WEEKEND, plan("Premium")))
case("fixed-segment", "two-fixed", "how many members are weekenders and night owls", count(WEEKEND, NIGHT))
case("fixed-segment", "fixed-or-fixed", "how many weekend readers or night owls", Decline())
case(
    "fixed-segment", "fixed-with-stated-number", "weekend readers with more than 6 visits", Decline("more|range|number")
)

# A member field's values: its enum, its synonyms, a plan.
case("member-field", "in-market", "how many members are in Northland", count(market("Northland")))
case("member-field", "in-market-synonym", "how many members in the north", count(market("Northland")))
case("member-field", "in-market-synonym-phrase", "members in the south coast", members(market("Southport")))
case("member-field", "lowercase-market", "members in northland", members(market("Northland")))
case("member-field", "on-plan", "members on the Premium plan", members(plan("Premium")))
case("member-field", "on-plan-bare", "members on Premium", members(plan("Premium")))
case("member-field", "plan-as-adjective", "premium members", members(plan("Premium")))
case("member-field", "plan-synonym", "members on the top tier plan", members(plan("Premium")))
case(
    "member-field",
    "market-and-plan",
    "members in the north on the top tier plan",
    members(market("Northland"), plan("Premium")),
)
case(
    "member-field",
    "interest-and-market",
    "members in Northland who love Mystery",
    members(market("Northland"), genre("Mystery", "love")),
)
case("member-field", "two-markets", "members in Northland and Southport", Decline("set|multiple"))
case("member-field", "either-market", "members in Northland or Southport", Decline())
case("member-field", "unknown-market", "members in Atlantis", Decline("atlantis"))
case("member-field", "outside-market", "members outside Northland", Decline())

# Numbers stated in words: the deterministic mode binds no stated threshold (the model mode does), so it declines.
case("number", "aged-over", "members aged over 40", Decline())
case("number", "over", "members over 40", Decline())
case("number", "age-above", "members with age above 40", Decline())
case("number", "aged-in-words", "members aged forty", Decline())
case("number", "score-above", "members who love Mystery above 0.9", Decline("above|range"))
case("number", "score-over", "members who love Mystery with a score over 0.9", Decline("over|range"))
case("number", "more-than", "how many members love Mystery more than 0.9", Decline())
case("number", "a-lot", "members who love Mystery a lot", Decline())
case("number", "adverb-grade", "members who really love Mystery", Decline())

# Governed metrics asked by name (with a universe), and what each needs.
case("metric", "by-name", "total members", measured("total_members", EVERY))
case("metric", "by-name-the", "the total members", measured("total_members", EVERY))
case("metric", "by-synonym", "membership size", measured("total_members", EVERY))
case("metric", "with-condition", "total members on Premium", measured("total_members", plan("Premium")))
case("metric", "synonym-with-condition", "membership size in Northland", measured("total_members", market("Northland")))
case("metric", "per-dimension", "membership size by plan", measured("total_members", EVERY, by="plan"))
case("metric", "filtered-by-name", "how many frequent readers", measured("frequent_reader_count", EVERY))
case(
    "metric",
    "filtered-with-market",
    "frequent readers in Northland",
    measured("frequent_reader_count", market("Northland")),
)
case(
    "metric",
    "filtered-with-interest",
    "frequent readers who love Mystery",
    measured("frequent_reader_count", genre("Mystery", "love")),
)
case(
    "metric",
    "filtered-per-dimension",
    "frequent readers on Premium by market",
    measured("frequent_reader_count", plan("Premium"), by="market"),
)
case("metric", "average-by-synonym", "mean visits by plan", measured("average_visits", EVERY, by="plan"))
case("metric", "average-by-name", "average visits", measured("average_visits", EVERY))
case(
    "metric",
    "average-by-name-per-dimension",
    "average visits by market",
    measured("average_visits", EVERY, by="market"),
)
case(
    "metric",
    "average-by-name-with-condition",
    "average visits for members on Premium",
    measured("average_visits", plan("Premium")),
)
case("metric", "average-what-is", "what is the average visits", measured("average_visits", EVERY))
case(
    "metric",
    "average-with-interest",
    "what is the mean visits for members who love Mystery",
    measured("average_visits", genre("Mystery", "love")),
)
case("metric", "sum-by-name", "late loan total", measured("late_loan_total", EVERY))
case("metric", "sum-by-name-what-is", "what is the late loan total", measured("late_loan_total", EVERY))
# A measure whose name carries a modifier word ("average", "late") is matched as a whole phrase, by name or synonym.
case("metric", "average-synonym-what-is", "what is the mean visits", measured("average_visits", EVERY))
case("metric", "average-the-per-dimension", "the average visits by plan", measured("average_visits", EVERY, by="plan"))
case(
    "metric",
    "average-for-interest",
    "average visits for members who love Mystery",
    measured("average_visits", genre("Mystery", "love")),
)
case("metric", "average-with-market", "average visits in Northland", measured("average_visits", market("Northland")))
case(
    "metric",
    "sum-by-name-show-me",
    "show me the late loan total by plan",
    measured("late_loan_total", EVERY, by="plan"),
)
case("metric", "modifier-before-a-fact-noun", "the average tickets", Decline())
case("metric", "segment-word-is-the-segment", "how many night owls", count(NIGHT))
case("metric", "segment-word-count", "night owls count", count(NIGHT))
# The metric's own words, then a segment's: the metric over that segment (the decline it had before was the accident of
# the "late" modifier being read as no measure at all).
case("metric", "segment-word-for-the-metric", "the late loan total for night owls", measured("late_loan_total", NIGHT))
case("metric", "segment-word-for-the-metric-bare", "late loan total for night owls", measured("late_loan_total", NIGHT))
case("metric", "unknown-measure", "total fines", Decline())
case("metric", "no-universe-unfiltered", "total members", Decline("universe|include|composition"), universe=False)
case(
    "metric",
    "no-universe-named-filter",
    "how many frequent readers",
    measured("frequent_reader_count", seg("weekendReaders", minVisits=8)),
    universe=False,
)
case(
    "metric",
    "no-universe-with-condition",
    "total members on Premium",
    measured("total_members", plan("Premium")),
    universe=False,
)
case("metric", "no-universe-count-of-all", "how many members", Decline("universe|include|composition"), universe=False)
case(
    "metric",
    "no-universe-condition-only",
    "how many members love Mystery",
    count(genre("Mystery", "love")),
    universe=False,
)

# Other measure shapes: a minimum, a maximum, a measure with a filter of its own, a superlative that is the author's
# synonym, and a measure over several conditions of different kinds.
case("measure-shape", "min-by-name", "minimum visits", measured("minimum_visits", EVERY))
case(
    "measure-shape",
    "min-by-synonym-superlative",
    "fewest visits in Northland",
    measured("minimum_visits", market("Northland")),
)
case(
    "measure-shape",
    "min-synonym-by-dimension",
    "the fewest visits by plan",
    measured("minimum_visits", EVERY, by="plan"),
)
case(
    "measure-shape",
    "max-what-is-by-dimension",
    "what is the maximum loans by plan",
    measured("maximum_loans", EVERY, by="plan"),
)
case("measure-shape", "max-singular", "maximum loan", measured("maximum_loans", EVERY))
case("measure-shape", "sum-with-its-own-filter", "night owl loan total", measured("night_owl_loan_total", EVERY))
case(
    "measure-shape",
    "sum-with-its-own-filter-and-two-conditions",
    "night owl loan total on Premium by market",
    measured("night_owl_loan_total", plan("Premium"), by="market"),
)
case(
    "measure-shape",
    "max-affinity-and-member-field",
    "maximum loans for members who love Mystery in Northland",
    measured("maximum_loans", genre("Mystery", "love"), market("Northland")),
)
case(
    "measure-shape",
    "count-measure-three-conditions",
    "total members who love Mystery on Premium in Northland",
    measured("total_members", genre("Mystery", "love"), market("Northland"), plan("Premium")),
)
case("measure-shape", "unknown-aggregate", "the sum of loans", Decline())
case("measure-shape", "superlative-before-a-noun-no-measure-has", "fewest members", Decline("fewest|unsupported"))
case("measure-shape", "ranking-word-is-no-measure", "top members", Decline("top|unsupported"))

# A condition with two numeric thresholds, each with its own default: the name is the condition.
heavy = fixed("heavyUsers")
case("two-numbers", "alone", "how many heavy users", count(heavy))
case(
    "two-numbers",
    "with-conditions",
    "heavy users on Premium who love Mystery",
    members(heavy, plan("Premium"), genre("Mystery", "love")),
)
case("two-numbers", "grouped", "how many heavy users in Northland by plan", per("plan", heavy, market("Northland")))
case("two-numbers", "with-a-stated-number", "heavy users with over 10 visits", Decline("over|range"))

# Values that are a prefix of another, hyphenated, punctuated, or inflected.
case("value-shape", "prefix-value-exact", "members who love Chess", members(hobby("Chess", "love")))
case("value-shape", "prefix-longer-value", "members who love Chess Club", members(hobby("ChessClub", "love")))
case("value-shape", "longer-value-plural", "members who love chess clubs", members(hobby("ChessClub", "love")))
case(
    "value-shape", "longer-value-with-article", "members who love the Chess club.", members(hobby("ChessClub", "love"))
)
case("value-shape", "hyphenated", "members who love Role-Playing!", members(hobby("RolePlaying", "love")))
case("value-shape", "hyphen-as-space", "members who like role playing", members(hobby("RolePlaying", "like")))
case(
    "value-shape",
    "class-word-before-hyphenated",
    "members who love hobby role-playing",
    members(hobby("RolePlaying", "love")),
)
case(
    "value-shape",
    "ampersand-and-apostrophe",
    "members who love O'Neil & Sons",
    members(publisher("OneilAndSons", "love")),
)
case("value-shape", "plural-of-a-value", "members who love Mysteries", members(genre("Mystery", "love")))
case(
    "value-shape",
    "prefix-then-another-value",
    "members who love Chess and like Kayaking",
    members(hobby("Chess", "love"), hobby("Kayaking")),
)
case("value-shape", "two-values-of-one-level", "members who love chess club and kayaking", Decline("intensity"))

case("measure-shape", "two-measures", "maximum loans and minimum visits", Decline("more than one"))
case(
    "measure-shape", "measure-over-a-fixed-segment", "minimum visits for night owls", measured("minimum_visits", NIGHT)
)
case("value-shape", "typo-in-a-longer-value", "members who love Chess clubb", Decline("clubb"))
case("value-shape", "another-trigger-before-a-longer-value", "members who study Chess Club", Decline("belongs to"))

# Grouping.
case("group-by", "members-by-market", "members by market", per("market", EVERY))
case("group-by", "count-by-plan", "count members by plan", per("plan", EVERY))
case("group-by", "per-market", "how many members per market", per("market", EVERY))
case("group-by", "condition-by-plan", "how many members love Mystery by plan", per("plan", genre("Mystery", "love")))
case(
    "group-by",
    "in-each-market",
    "how many members love Mystery in each market",
    per("market", genre("Mystery", "love")),
)
case("group-by", "per-with-hobby", "members per plan who love Chess", per("plan", hobby("Chess", "love")))
case("group-by", "per-market-after", "members who love Mystery per market", per("market", genre("Mystery", "love")))
case("group-by", "two-dimensions", "how many members love Mystery by market and plan", Decline("group"))
case("group-by", "unknown-dimension", "members by shoe size", Decline("dimension"))

# A value two classes share ("Harbor" is a genre and a topic): no answer unless a word picks the class.
case("shared-value", "love", "how many members love Harbor", Decline(also=AMBIGUOUS))
case("shared-value", "like", "members who like Harbor", Decline(also=AMBIGUOUS))
case("shared-value", "interested-in", "members interested in Harbor", Decline(also=AMBIGUOUS))
case("shared-value", "bare", "Harbor", Decline(also=AMBIGUOUS), known=KNOWN_PRESET)
case("shared-value", "with", "members with Harbor", Decline(also=AMBIGUOUS), known=KNOWN_PRESET)
case("shared-value", "love-and-another", "members who love Harbor and like Chess", Decline(also=AMBIGUOUS))
case("shared-value", "after-another", "members who love Mystery and love Harbor", Decline(also=AMBIGUOUS))
case("shared-value", "with-attribute", "members who love Harbor in Northland", Decline(also=AMBIGUOUS))
case("shared-value", "genre-word", "members who love the genre Harbor", members(genre("Harbor", "love")))
case("shared-value", "genre-word-bare", "members who love genre Harbor", members(genre("Harbor", "love")))
case(
    "shared-value",
    "as-a-genre",
    "members who love Harbor as a genre",
    members(genre("Harbor", "love")),
    known=KNOWN_PRESET,
)
case(
    "shared-value", "genre-after", "members who love Harbor genre", members(genre("Harbor", "love")), known=KNOWN_PRESET
)
case("shared-value", "topic-word", "members who love the topic Harbor", members(topic("Harbor", "love")))
case(
    "shared-value",
    "as-a-topic",
    "members who love Harbor as a topic",
    members(topic("Harbor", "love")),
    known=KNOWN_PRESET,
)
case(
    "shared-value", "topic-after", "members who love Harbor topic", members(topic("Harbor", "love")), known=KNOWN_PRESET
)
case("shared-value", "trigger-of-one-class", "members who follow Harbor", members(topic("Harbor")))
case("shared-value", "other-trigger-of-one-class", "members who study Harbor", members(topic("Harbor")))
case("shared-value", "a-trigger-of-neither", "members who read Harbor", Decline())
case("shared-value", "one-class-only-genre", "members who love Poetry", members(genre("Poetry", "love")))
case("shared-value", "one-class-only-topic", "members who love Sailing", members(topic("Sailing", "love")))

# A short label the graph holds for a node, and names that are only part of one.
case("short-label", "alt-label", "members who love BLB", members(publisher("BlueLanternBooks", "love")))
case("short-label", "alt-label-lowercase", "members who love blb", members(publisher("BlueLanternBooks", "love")))
case("short-label", "alt-label-of-the-name", "members who love Northwind", members(publisher("NorthwindPress", "love")))
case(
    "short-label", "full-name", "how many members love Blue Lantern Books", count(publisher("BlueLanternBooks", "love"))
)
case(
    "short-label",
    "full-name-two-words",
    "members who love Northwind Press",
    members(publisher("NorthwindPress", "love")),
)
case("short-label", "part-of-a-name", "how many members love Blue Lantern", Decline())
case("short-label", "short-label-and-word", "members who love BLB Books", Decline())
case("short-label", "article-and-part", "members who love the Blue Lantern", Decline())
case("short-label", "one-word-of-a-name", "members who love Lantern", Decline())
case("short-label", "synonym-of-a-value", "how many members love sci-fi", count(genre("ScienceFiction", "love")))
case("short-label", "synonym-spelled-out", "members who love science fiction", members(genre("ScienceFiction", "love")))
case("short-label", "synonym-without-hyphen", "members who love sci fi", members(genre("ScienceFiction", "love")))
case(
    "short-label",
    "synonym-that-holds-a-preset-word",
    "members who like love stories",
    members(genre("Romance", "like")),
)

# A value the catalog does not hold, or misspells.
case("unknown", "typo-genre", "how many members love Mystry", Decline("unrecognised"))
case("unknown", "typo-genre-two", "members who love Mistery", Decline("unrecognised"))
case("unknown", "typo-hobby", "members who love Pottry", Decline("unrecognised"))
case("unknown", "typo-publisher", "members who love Blue Lntern Books", Decline("unrecognised"))
# A name's last word with its final letter dropped ("Press" -> "Pres") is a misspelling, not an inflection; a shorter or
# ambiguous fragment ("Blue Lantern", "Quarry") declines too, see short-label and multi-word.
case("unknown", "last-letter-of-a-name-dropped", "members who love Northwind Pres", Decline("unrecognised"))
case("unknown", "not-a-value", "members who love Zebra", Decline("unrecognised"))
case("unknown", "not-a-value-with-market", "how many members love Atlantis", Decline("unrecognised"))
case("unknown", "any-value", "members who love any genre", Decline())
case("unknown", "all-values", "members who love all genres", Decline())
case("unknown", "anything", "members who love anything", Decline())
case("unknown", "a-value-class-word-alone", "members who love books", Decline())

# Pronouns and function words that are also a label ("It", "Us", "One" are topics).
case("function-word", "love-it", "members who love it", Decline())
case("function-word", "like-us", "members who like us", Decline())
case("function-word", "love-one", "how many members love one", Decline())
case("function-word", "obsessed-with-it", "members who are obsessed with it", Decline())
case("function-word", "it-then-a-value", "members who love it and like Mystery", Decline())
case("function-word", "one-member", "one member who loves Mystery", Decline())
case("function-word", "which-love-it", "which members love it", Decline())
case("function-word", "like-it-count", "how many members like it", Decline())
case("function-word", "love-us-count", "how many members love us", Decline())

# Multi-word values, and parts of them: a part binds only where the 80 percent share rule allows it.
case("multi-word", "three-words", "members who love deep sea diving", members(topic("DeepSeaDiving", "love")))
case("multi-word", "two-words-of-three", "members who love sea diving", Decline())
case("multi-word", "one-word-of-three", "members who love diving", Decline())
case("multi-word", "first-two-of-three", "members who love deep sea", Decline())
case(
    "multi-word", "genre-two-words", "members who love historical fiction", members(genre("HistoricalFiction", "love"))
)
case("multi-word", "genre-first-word", "members who love historical", Decline())
case("multi-word", "genre-second-word", "members who love fiction", Decline())
case("multi-word", "publisher-lowercase", "members who love quarry hill", members(publisher("QuarryHill", "love")))
case("multi-word", "publisher-first-word", "members who love Quarry", Decline())
case("multi-word", "publisher-second-word", "members who love Hill", Decline())
case("multi-word", "split-single-word", "members who love bird watching", Decline())
case("multi-word", "single-word-hobby", "members who love Birdwatching", members(hobby("Birdwatching", "love")))
case("multi-word", "plural-of-a-part", "members who love birds", Decline())

# Case and punctuation.
case("case", "upper-value", "members who love MYSTERY", members(genre("Mystery", "love")))
case("case", "lower-value", "members who love mystery", members(genre("Mystery", "love")))
case("case", "all-upper", "LOVE MYSTERY", members(genre("Mystery", "love")))
case("case", "title-and-question-mark", "Members Who Love Mystery?", members(genre("Mystery", "love")))
case("case", "trailing-full-stop", "members who love Mystery.", members(genre("Mystery", "love")))
case("case", "trailing-comma", "members who love Mystery,", members(genre("Mystery", "love")))
case("case", "double-space-and-bangs", "members who love  mystery !!", members(genre("Mystery", "love")))
case("case", "quoted-value", "members who love 'Mystery'", members(genre("Mystery", "love")))
case("case", "followed-by-a-count", "members who love Mystery. How many?", count(genre("Mystery", "love")))
case("case", "upper-synonym", "how many MEMBERS love sci-fi", count(genre("ScienceFiction", "love")))
case("case", "upper-market", "MEMBERS IN NORTHLAND", members(market("Northland")))

# Another entity's noun: a record reached by an incoming edge (ticket), and an individual (person).
case(
    "other-entity",
    "ticket-count",
    "how many tickets",
    {"entity": "ticket", "segments": [seg("everyTicket")], "read": "count"},
)
case(
    "other-entity",
    "ticket-list",
    "list the tickets",
    {"entity": "ticket", "segments": [seg("everyTicket")], "read": "members"},
)
case(
    "other-entity",
    "ticket-field",
    "how many critical tickets",
    {"entity": "ticket", "segments": [seg("ticketSeverity", severity="Critical")], "read": "count"},
)
case(
    "other-entity",
    "ticket-field-after",
    "how many tickets are high severity",
    {"entity": "ticket", "segments": [seg("ticketSeverity", severity="High")], "read": "count"},
)
case(
    "other-entity",
    "ticket-fixed",
    "how many stale tickets",
    {"entity": "ticket", "segments": [seg("staleTickets")], "read": "count"},
)
case(
    "other-entity",
    "ticket-two-conditions",
    "how many stale tickets are critical",
    {
        "entity": "ticket",
        "segments": [seg("staleTickets"), seg("ticketSeverity", severity="Critical")],
        "read": "count",
    },
)
case(
    "other-entity",
    "ticket-grouped",
    "tickets by severity",
    {
        "entity": "ticket",
        "segments": [seg("everyTicket")],
        "metrics": ["member_count"],
        "groupBy": [{"field": "tickets.severity"}],
    },
)
case(
    "other-entity",
    "member-raised-ticket",
    "how many members raised a billing ticket",
    count(seg("raisedAbout", topic="Billing")),
)
case(
    "other-entity",
    "member-filed-ticket",
    "members who filed an access ticket",
    members(seg("raisedAbout", topic="Access")),
)
case(
    "other-entity",
    "member-raised-and-interest",
    "members who love Mystery and raised a billing ticket",
    members(genre("Mystery", "love"), seg("raisedAbout", topic="Billing")),
)
case("other-entity", "both-entities", "how many members and tickets", Decline("names"))
case("other-entity", "members-with-ticket-fixed", "how many members have stale tickets", Decline("names"))
case(
    "other-entity",
    "tickets-raised-by-members",
    "how many tickets did members raise",
    Decline(also=("member: ", "ticket: ")),
)
case("other-entity", "tickets-about-a-topic", "how many tickets about billing", Decline())
case(
    "other-entity",
    "person-count",
    "how many individuals",
    {"entity": "person", "segments": [seg("everyPerson")], "read": "count"},
)
case(
    "other-entity",
    "person-field",
    "how many people are children",
    {"entity": "person", "segments": [seg("personRole", role="Child")], "read": "count"},
)
case(
    "other-entity",
    "person-field-synonym",
    "how many individuals are grown-ups",
    {"entity": "person", "segments": [seg("personRole", role="Adult")], "read": "count"},
)
case(
    "other-entity",
    "person-list",
    "list the individuals",
    {"entity": "person", "segments": [seg("everyPerson")], "read": "members"},
)
case(
    "other-entity",
    "person-field-synonym-plural",
    "individuals who are teens",
    {"entity": "person", "segments": [seg("personRole", role="Teen")], "read": "members"},
)
case(
    "other-entity",
    "person-field-before-noun",
    "how many adult individuals",
    {"entity": "person", "segments": [seg("personRole", role="Adult")], "read": "count"},
)
case(
    "other-entity",
    "person-table-noun",
    "which persons are adults",
    {"entity": "person", "segments": [seg("personRole", role="Adult")], "read": "members"},
)
case("other-entity", "person-with-a-member-condition", "how many individuals love Mystery", Decline("mystery"))
case("other-entity", "person-two-values-of-a-field", "how many people are children and teens", Decline("set|multiple"))
case("other-entity", "person-and-member", "how many individuals and members", Decline("names"))
# "people" names the person entity, which has no hobby condition: counting members instead would answer another
# question, so the question declines, saying it names another entity (it counted members while the person entity,
# which has no condition of its own, was invisible to the noun check).
case("other-entity", "person-noun-is-no-member-noun", "how many people love Chess", Decline("names person"))
case("other-entity", "person-noun-with-a-member-condition", "members and individuals who love Mystery", Decline())
case("other-entity", "unknown-entity-noun", "customers who love Mystery", Decline())

# When another entity also shaped or failed on the question, the decline keeps each entity's own reason ("member: ...")
# instead of being replaced by the message that the question names another entity.
case("decline-reasons", "other-entity-shaped-it", "how many members like it", Decline(also=("member: ",)))
case("decline-reasons", "other-entity-shaped-it-short", "members like it", Decline(also=("member: ",)))
case("decline-reasons", "members-and-tickets", "how many members and tickets", Decline(also=("member: ",)))
case(
    "decline-reasons",
    "members-with-ticket-condition",
    "how many members have stale tickets",
    Decline(also=("member: ",)),
)
case(
    "decline-reasons",
    "no-entity-shaped-it",
    "how many stale tickets in Northland",
    Decline(also=("member: ", "ticket: ")),
)
case(
    "decline-reasons",
    "no-entity-shaped-it-members",
    "how many members love Mystery and tickets",
    Decline(also=("member: ", "ticket: ")),
)
case(
    "decline-reasons",
    "each-entity-says-why",
    "how many tickets love Mystery",
    Decline(also=("member: ", "ticket: ", "mystery")),
)

# Triggers two segments share (the value's class picks the segment) and a trigger another segment owns.
case("shared-trigger", "topic-value", "members who follow Gardening", members(topic("Gardening")))
case("shared-trigger", "hobby-value", "members who follow Chess", members(hobby("Chess")))
case("shared-trigger", "own-trigger-topic", "members who study Astronomy", members(topic("Astronomy")))
case("shared-trigger", "own-trigger-hobby", "members who enjoy Chess", members(hobby("Chess")))
case(
    "shared-trigger",
    "own-trigger-publisher",
    "members who buy from Northwind Press",
    members(publisher("NorthwindPress")),
)
# A trigger a segment declares, before a value of another class: the relation said is not the one the value's class has.
case(
    "shared-trigger",
    "another-segments-trigger-genre",
    "members who buy from Mystery",
    Decline("belongs to", also=("publisherInterest", "mystery", "genre")),
)
case(
    "shared-trigger",
    "another-segments-trigger-hobby",
    "members who study Chess",
    Decline("belongs to", also=("topicInterest", "chess", "hobby")),
)
case(
    "shared-trigger",
    "trigger-two-segments-share-other-class",
    "members who follow Mystery",
    Decline("belongs to", also=("hobbyInterest", "topicInterest", "genre")),
)
case(
    "shared-trigger",
    "trigger-of-hobby-before-a-topic",
    "members who enjoy Gardening",
    Decline("belongs to", also=("hobbyInterest", "topic")),
)
case(
    "shared-trigger",
    "trigger-of-publisher-before-a-hobby",
    "members who buy from Chess",
    Decline("belongs to", also=("publisherInterest", "hobby")),
)
case(
    "shared-trigger",
    "segment-name-before-another-class",
    "members with hobby interest in Mystery",
    Decline("belongs to", also=("hobbyInterest", "genre")),
)
case(
    "shared-trigger",
    "another-trigger-then-own-value",
    "members who buy from Mystery and enjoy Chess",
    Decline("belongs to"),
)
case(
    "shared-trigger",
    "own-trigger-with-two-values",
    "members who follow Gardening and enjoy Chess",
    members(topic("Gardening"), hobby("Chess")),
)
case("shared-trigger", "no-trigger-declared", "members who read Mystery", Decline())
case(
    "shared-trigger",
    "trigger-with-market",
    "members who follow Gardening in Northland",
    members(topic("Gardening"), market("Northland")),
)
case(
    "shared-trigger",
    "trigger-and-preset",
    "members who follow Gardening and love Chess",
    members(topic("Gardening"), hobby("Chess", "love")),
)

# A term two definitions of one entity say is not well defined: the question is declined, and the reason names the term
# and every definition that says it. The catalog shapes are ``tier1_matrix_fixtures.VARIANTS``; each case runs under
# both registration orders. A word one of them alone says, a longer name that holds the term, and a catalog the caller
# reads only one of them in, are not ambiguous.
THREE = ("mystery reader count", "core_reader_count", "wide_reader_count", "strict_reader_count")
TWO_FANS = ("mystery fans", "looseFans", "tightFans")
_CORE = measured("core_reader_count", EVERY)


def _collides(name: str, question: str, variant: str, *also: str, **kw: Any) -> None:
    case("shared-term", name, question, Decline("does not say which", also), variant=variant, **kw)


def _answers(name: str, question: str, variant: str, expect: dict[str, Any]) -> None:
    case("shared-term", name, question, expect, variant=variant)


# The reported shapes: three metrics say one term (the genre word in it is not read as a value instead), two segments
# say one synonym (not picked by name).
_collides("three-metrics-what-is", "What is the mystery reader count?", "three-metrics-one-synonym", *THREE)
_collides("three-metrics-how-many", "how many mystery reader count", "three-metrics-one-synonym", *THREE)
_collides("three-metrics-by-plan", "mystery reader count by plan", "three-metrics-one-synonym", *THREE)
_answers("three-metrics-a-name-of-one", "what is the core reader count", "three-metrics-one-synonym", _CORE)
_answers(
    "three-metrics-genre-alone",
    "how many members love Mystery",
    "three-metrics-one-synonym",
    count(genre("Mystery", "love")),
)
_collides("two-segments-how-many", "How many members are mystery fans?", "two-segments-one-synonym", *TWO_FANS)
_collides("two-segments-list", "list the mystery fans", "two-segments-one-synonym", *TWO_FANS)
_collides("two-segments-negated", "members who are not mystery fans", "two-segments-one-synonym", *TWO_FANS)
_collides("two-segments-singular", "how many mystery fan", "two-segments-one-synonym", *TWO_FANS)
_collides("two-segments-with-a-market", "mystery fans in Northland", "two-segments-one-synonym", *TWO_FANS)
# What a caller cannot read is no candidate.
_answers(
    "one-segment-readable", "How many members are mystery fans?", "two-segments-one-hidden", count(fixed("looseFans"))
)
_answers("one-metric-readable", "what is the mystery reader count", "three-metrics-two-hidden", _CORE)
# A metric and a segment, a metric and a metric, by name or by synonym.
_collides(
    "metric-and-segment-synonym",
    "how many night owls",
    "metric-synonym-is-segment-synonym",
    "night owls",
    "nightOwls",
    "overdue_loan_total",
)
_collides(
    "metric-name-is-segment-name",
    "how many weekend readers",
    "metric-named-like-segment",
    "weekend readers",
    "weekendReaders",
    "weekend_readers",
)
_collides(
    "metric-name-is-segment-synonym",
    "how many weekenders",
    "metric-named-like-segment-synonym",
    "weekenders",
    "weekendReaders",
    "weekenders",
)
_collides(
    "metric-synonym-is-metric-name",
    "what is the average visits",
    "metric-synonym-is-metric-name",
    "average visits",
    "average_visits",
    "visit_mean",
)
_collides(
    "segment-and-metric-synonym",
    "how many mystery fans",
    "segment-and-metric-one-synonym",
    "mystery fans",
    "looseFans",
    "mystery_fan_total",
)
# A trigger and a preset two definitions say.
_collides(
    "two-segments-one-trigger",
    "how many members borrow often",
    "two-segments-one-trigger",
    "borrow often",
    "bookBorrowers",
    "mediaBorrowers",
)
_answers("one-trigger-own-name", "how many book borrowers", "two-segments-one-trigger", count(fixed("bookBorrowers")))
# Two value segments of one class share a preset: the value's class cannot tell them apart (the value reading's reason).
case(
    "shared-term",
    "same-class-one-preset",
    "members who love Mystery",
    Decline("", ("love", "genreFavourites", "genreInterest")),
    variant="same-class-one-preset",
)
# Value segments of other classes do not make a shared trigger ambiguous: the value's class decides.
case(
    "shared-term",
    "same-class-one-trigger-other-class",
    "members who follow Chess",
    members(hobby("Chess")),
    variant="same-class-one-trigger",
)
case(
    "shared-term",
    "same-class-one-trigger",
    "members who follow Gardening",
    Decline("", ("follow", "topicFavourites", "topicInterest")),
    variant="same-class-one-trigger",
)
# A longer name holds the term; a word of one alone settles it.
_answers(
    "longer-name-holds-the-term",
    "how many mystery fans club",
    "shared-term-inside-a-longer-name",
    count(fixed("mysteryFansClub")),
)
_collides(
    "longer-name-term-alone",
    "how many mystery fans",
    "shared-term-inside-a-longer-name",
    "mystery fans",
    "looseFans",
    "tightFans",
)
# A phrase one of them says, elsewhere in the question, is another mention: it does not say which one the term means.
_collides(
    "own-synonym-beside-the-term",
    "how many mystery fans and whodunit fans",
    "shared-term-and-an-own-synonym",
    "mystery fans",
    "looseFans",
    "tightFans",
)
_collides(
    "own-synonym-before-the-term",
    "how many whodunit fans or mystery fans",
    "shared-term-and-an-own-synonym",
    "mystery fans",
    "looseFans",
    "tightFans",
)
_collides(
    "own-name-and-the-shared-trigger",
    "how many book borrowers who borrow often",
    "two-segments-one-trigger",
    "borrow often",
    "bookBorrowers",
    "mediaBorrowers",
)
_collides(
    "metric-name-beside-the-shared-term",
    "what is the mystery reader count and the core reader count",
    "three-metrics-one-synonym",
    *THREE,
)
# The longer name of one of them, in one mention, is that definition.
_answers(
    "own-longer-name", "how many strict mystery fans", "shared-term-and-an-own-modifier", count(fixed("tightFans"))
)
# The matcher reads "later" as "late" in a registered phrase: such a question is the term, not a different one the
# registration order may answer.
_collides(
    "term-read-up-to-inflection",
    "how many members have later loans",
    "shared-term-and-a-near-word",
    "late loans",
    "lateBorrowers",
    "lateReturners",
)
_answers("own-synonym-alone", "how many whodunit fans", "shared-term-and-an-own-synonym", count(fixed("looseFans")))
# One definition the catalog lists twice is one definition.
_answers("one-metric-twice", "what is the mystery reader count", "one-metric-listed-twice", _CORE)
_answers("one-segment-twice", "how many mystery fans", "one-segment-listed-twice", count(fixed("looseFans")))

# Reading the grid against the registration order is done by the test, not by cases.

# A class word that is also a value of another class: a topic labelled "Genres", a hobby labelled "Publisher"
# (``tier1_matrix_fixtures.CLASS_WORD_VALUES``). Right before a value of the class it names, the word names that class
# and is no value; with no such value after it, it is a class word or a value, and nothing says which. A level word
# that leads a list grades its first value only, however the next value is introduced: a guess either way.
CLASS_WORD_CASES: list[Case] = []


def class_word(name: str, question: str, expect: dict[str, Any] | Decline) -> None:
    CLASS_WORD_CASES.append(Case("class-word-value", name, question, expect))


_NAMES_A_CLASS = Decline("names a class")
_ONE_LEVEL = Decline("intensity")
class_word("love-the-genre", "how many members love the genre Mystery", count(genre("Mystery", "love")))
class_word("obsessed-the-genre", "members obsessed with the genre Poetry", members(genre("Poetry", "obsessed with")))
class_word("like-the-genre", "members who like the genre Mystery", members(genre("Mystery", "like")))
class_word("genre-no-article", "members who love genre Mystery", members(genre("Mystery", "love")))
class_word("genre-shared-value", "members interested in the genre Harbor", members(genre("Harbor", "interested in")))
class_word("love-the-publisher", "members who love the publisher Quarry Hill", members(publisher("QuarryHill", "love")))
class_word(
    "interested-the-publisher",
    "members interested in the publisher Quarry Hill",
    members(publisher("QuarryHill", "interested in")),
)
class_word("class-word-alone", "how many members are interested in genre", _NAMES_A_CLASS)
class_word("class-word-alone-the", "members who love the publisher", _NAMES_A_CLASS)
class_word("class-word-as-value", "members who love Genres", _NAMES_A_CLASS)
class_word("class-word-before-another-class", "members who love the genre Gardening", _NAMES_A_CLASS)
class_word("value-after-its-class", "members who love the topic Genres", members(topic("Genres", "love")))
class_word("value-after-its-class-hobby", "members who love the hobby Publisher", members(hobby("Publisher", "love")))
class_word("topic-word", "members who love the topic Gardening", members(topic("Gardening", "love")))
class_word("plain-value", "members who love Mystery", members(genre("Mystery", "love")))
class_word(
    "each-its-level",
    "members who love Mystery and love Poetry",
    members(genre("Mystery", "love"), genre("Poetry", "love")),
)
class_word(
    "each-its-level-class-word",
    "members who love Quarry Hill and love the topic Gardening",
    members(publisher("QuarryHill", "love"), topic("Gardening", "love")),
)
class_word("one-level-then-class-word", "members who love Quarry Hill and the topic Gardening", _ONE_LEVEL)
class_word("one-level-then-bare-class-word", "members who love Quarry Hill and topic Gardening", _ONE_LEVEL)
class_word("one-level-then-genre-word", "members who love Gardening and the genre Poetry", _ONE_LEVEL)
class_word("one-level-comma-class-word", "members who love Quarry Hill, the topic Gardening", _ONE_LEVEL)
class_word("one-level-two-values", "members who love Mystery and Poetry", _ONE_LEVEL)
# A comma, a colon or a dash between a class-word value and the next value lists two values: never read as a class word.
for _name, _q in [
    ("listed-comma", "how many members love Genres, Mystery"),
    ("listed-comma-like", "members who like Genres, Mystery"),
    ("listed-comma-hobby", "members who love Publisher, Quarry Hill"),
    ("listed-colon", "members who love Publisher: Quarry Hill"),
    ("listed-spaced-comma", "members who love Publisher , Quarry Hill"),
    ("listed-dash", "members who love Publisher - Quarry Hill"),
]:
    class_word(_name, _q, Decline())
# The class word after the value names its class too; a value labelled like a class is that value before its own one.
class_word("class-word-after", "members interested in the Mystery genre", members(genre("Mystery", "interested in")))
class_word("class-word-after-bare", "members who love Mystery genre", members(genre("Mystery", "love")))
class_word(
    "class-word-after-publisher", "members who love the Quarry Hill publisher", members(publisher("QuarryHill", "love"))
)
class_word("own-class-word-after", "members who love the Genres topic", members(topic("Genres", "love")))
class_word("own-class-word-after-hobby", "members who love the Publisher hobby", members(hobby("Publisher", "love")))
# An adverb before a level word grades it ("SLIGHTLY like"): never dropped to answer at the plain level.
for _adverb in ("slightly", "mildly", "moderately", "marginally"):
    class_word(f"adverb-{_adverb}-like", f"members who {_adverb} like Mystery", Decline())
    class_word(f"adverb-{_adverb}-love-the-genre", f"members who {_adverb} love the genre Mystery", Decline())
# Two level words lead one value ("LIKE LOVE Mystery"): nothing says which sets the level, so it declines.
class_word("two-level-words-like-love", "members who like love Mystery", Decline("two level words"))
class_word(
    "two-level-words-interested-obsessed", "members interested in obsessed with Mystery", Decline("two level words")
)
class_word("two-level-words-love-like-count", "how many members love like Mystery", Decline("two level words"))
class_word("adverb-kind-of-like", "how many members kind of like Mystery", Decline())
class_word("adverb-sort-of-love", "members who sort of love Mystery", Decline())
class_word(
    "adverb-as-well-as",
    "members who love Mystery as well as like Chess",
    members(genre("Mystery", "love"), hobby("Chess", "like")),
)
# A preposition hangs the value after it off the fact before it, across an article or a class word as well.
_QUALIFIES = Decline("qualifies the previous fact")
class_word("value-off-a-fact", "members who love Mystery at Quarry Hill", _QUALIFIES)
class_word("value-off-a-fact-article", "members who love Mystery at the Quarry Hill", _QUALIFIES)
class_word("value-off-a-fact-class-word", "members who love Mystery at the publisher Quarry Hill", _QUALIFIES)
class_word(
    "member-field-after-a-fact",
    "members who love Mystery in the Northland",
    members(genre("Mystery", "love"), market("Northland")),
)


# --- the harness -----------------------------------------------------------------------------------------------------


class _Reader:
    """Stands in for the catalog reader: hands the governed route the matrix's views."""

    def __init__(self, matrix: tuple[MatcherView, ...]) -> None:
        self._views = matrix

    async def views(self, *_: object, **__: object) -> tuple[MatcherView, ...]:
        return self._views

    async def read(self, *_: object, **__: object) -> tuple[tuple[MatcherView, ...], str]:
        return self._views, ""


@cache
def _views(universe: bool, reverse: bool, variant: str = "", subscriber: bool = False) -> tuple[MatcherView, ...]:
    return views(universe=universe, reverse=reverse, variant=variant, subscriber=subscriber)


@dataclass
class Outcome:
    """What the route did with a question: the call it composed, or why it did not answer."""

    call: dict[str, Any] | None = None
    status: str = ""
    reason: str = ""
    sent: list[dict[str, Any]] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)


def _normal(call: dict[str, Any]) -> dict[str, Any]:
    """A call in a form that compares: no members bound, segments in a fixed order.

    A level equal to the segment's own default (0.5, the "like" preset) is the same call whether stated or left to the
    engine, so it compares as left out.
    """
    out = {k: v for k, v in call.items() if k != "maxMembers"}
    entries = [
        {**s, "params": {k: v for k, v in s.get("params", {}).items() if (k, v) != ("minScore", 0.5)}}
        for s in out.get("segments", [])
    ]
    out["segments"] = sorted(entries, key=lambda s: json.dumps(s, sort_keys=True))
    return out


async def resolve(
    question: str,
    *,
    universe: bool = True,
    reverse: bool = False,
    matcher: Any = None,
    execute: bool = False,
    variant: str = "",
    subscriber: bool = False,
    matrix: tuple[MatcherView, ...] | None = None,
) -> Outcome:
    """Send ``question`` through governed Tier 1 over the matrix catalog (or ``matrix``); the call sent is the call."""
    sent: list[dict[str, Any]] = []

    def route(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "ok", "value": 3, "answerExecutions": 1})

    client = route_client(route, API)
    views = matrix or _views(universe, reverse, variant, subscriber)
    tier1 = GovernedTier1(client, _Reader(views), matcher or SpacyMatcher())  # type: ignore[arg-type]
    trace = TraceCollector()
    request = InvokeRequest(query=question, namespace=NS, options={})
    outcome = await tier1.resolve(request, TOKEN, trace)
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    if outcome.response is None:
        return Outcome(None, step.status, str(step.detail.get("reason") or step.detail), sent, dict(step.detail))
    call = sent[0] if sent else None
    return Outcome(_normal(call) if call else None, step.status, "", sent)


def _check(case_: Case | Any, got: Outcome) -> None:
    expect = case_.expect
    if isinstance(expect, Decline):
        assert got.call is None, f"must decline, answered {json.dumps(got.call, sort_keys=True)}"
        assert got.sent == [], "a declined question sent a call"
        if expect.why:
            assert any(w in got.reason.lower() for w in expect.why.split("|")), (
                f"declined for another reason: {got.reason}"
            )
        missing = [w for w in expect.also if w.lower() not in got.reason.lower()]
        assert not missing, f"the decline reason lacks {missing}: {got.reason}"
        return
    assert got.call is not None, f"must answer {json.dumps(_normal(expect), sort_keys=True)}, declined: {got.reason}"
    assert got.call == _normal(expect)


def _params(cases: Sequence[Case]) -> list[Any]:
    out = []
    for c in cases:
        for reverse in (False, True):
            marks = [pytest.mark.xfail(reason=c.known, strict=True)] if c.known else []
            out.append(pytest.param(c, reverse, id=f"{c.id}[{'reverse' if reverse else 'forward'}]", marks=marks))
    return out


@pytest.mark.parametrize(("case_", "reverse"), _params(CASES))
async def test_a_question_gives_the_call_it_must_or_declines(case_: Case, reverse: bool) -> None:
    _check(case_, await resolve(case_.question, universe=case_.universe, reverse=reverse, variant=case_.variant))


@cache
def _class_word_views(reverse: bool) -> tuple[MatcherView, ...]:
    return views(reverse=reverse, values=values_with_class_words())


@pytest.mark.parametrize(("case_", "reverse"), _params(CLASS_WORD_CASES))
async def test_a_class_word_names_its_class_and_one_level_word_grades_one_value(case_: Case, reverse: bool) -> None:
    _check(case_, await resolve(case_.question, matrix=_class_word_views(reverse)))


def test_the_grid_covers_every_kind_of_segment_and_enough_questions() -> None:
    assert len(CASES) >= 120
    assert len({c.id for c in CASES}) == len(CASES), "two cases share an id"
    assert len({c.question for c in CASES if c.universe}) >= 120
    answered = {s["segment"] for c in CASES if isinstance(c.expect, dict) for s in c.expect["segments"]}
    assert answered >= {
        "genreInterest",
        "topicInterest",
        "publisherInterest",
        "hobbyInterest",
        "weekendReaders",
        "nightOwls",
        "inMarket",
        "onPlan",
        "raisedAbout",
        "ticketSeverity",
        "staleTickets",
        "personRole",
        "everyMember",
    }


def test_the_matrix_catalog_holds_each_kind_of_segment_and_metric() -> None:
    by_entity = {v.entity: v for v in _views(True, False)}
    member = by_entity["member"]
    assert {d.name for d in member.definitions} >= {
        "genreInterest",
        "topicInterest",
        "publisherInterest",
        "hobbyInterest",
        "weekendReaders",
        "nightOwls",
        "ageOver",
        "heavyUsers",
        "raisedAbout",
    }
    assert set(member.dimension_segments) == {"market", "plan"} and member.universe == "everyMember"
    assert set(member.measures) == {
        "frequent_reader_count",
        "total_members",
        "average_visits",
        "late_loan_total",
        "minimum_visits",
        "maximum_loans",
        "night_owl_loan_total",
    }
    assert "night owls" not in {s for d in member.definitions if d.name == "late_loan_total" for s in d.synonyms}
    assert {v.entity for v in _views(True, False)} == {"member", "ticket", "person"}
    assert member.values.resolve(["harbor"]) is None  # two classes claim it: resolved only in context
    assert _views(False, False)[0].universe is None or all(v.universe is None for v in _views(False, False))


# --- the model reading: a stub proposes, the real grounder decides ----------------------------------------------------


class _Proposes:
    """A model stand-in that proposes one intent, whatever the question."""

    def __init__(self, intent: dict[str, Any]) -> None:
        self.intent = ProposedIntent.model_validate(intent)

    async def extract(self, question: str, catalog: object, values: object, language: str) -> ProposedIntent:
        return self.intent


def _c(metric: str, params: dict[str, Any] | None = None, *, preset: str | None = None, exclude: bool = False) -> dict:
    cond: dict[str, Any] = {"metric": metric, "params": params or {}}
    if preset:
        cond["preset"] = preset
    if exclude:
        cond["polarity"] = "exclude"
    return cond


def _number(value: float, quote: str, comparator: str) -> dict[str, Any]:
    return {"value": value, "quote": quote, "comparator": comparator}


@dataclass(frozen=True)
class ModelCase:
    """A question, the intent a stub model proposes for it, and what the grounder must make of it."""

    name: str
    question: str
    intent: dict[str, Any]
    expect: dict[str, Any] | Decline
    known: str | None = None
    universe: bool = True
    variant: str = ""


MODEL_CASES = [
    ModelCase(
        "genre-with-preset",
        "how many members love Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="love")], "read": "count"},
        count(genre("Mystery", "love")),
    ),
    ModelCase(
        "topic-with-preset",
        "members who like Gardening",
        {"conditions": [_c("topicInterest", {"topic": "Gardening"}, preset="like")]},
        members(topic("Gardening", "like")),
    ),
    ModelCase(
        "publisher-short-label",
        "members who love BLB",
        {"conditions": [_c("publisherInterest", {"publisher": "BLB"}, preset="love")]},
        members(publisher("BlueLanternBooks", "love")),
    ),
    ModelCase(
        "hobby-second-hop",
        "members interested in Chess",
        {"conditions": [_c("hobbyInterest", {"hobby": "Chess"}, preset="interested in")]},
        members(hobby("Chess", "interested in")),
    ),
    ModelCase(
        "value-synonym",
        "members who love sci-fi",
        {"conditions": [_c("genreInterest", {"genre": "sci-fi"}, preset="love")]},
        members(genre("ScienceFiction", "love")),
    ),
    ModelCase(
        "no-preset",
        "members who follow Gardening",
        {"conditions": [_c("topicInterest", {"topic": "Gardening"})]},
        members(topic("Gardening")),
    ),
    ModelCase(
        "two-types-own-presets",
        "members who love Mystery and like Chess",
        {
            "conditions": [
                _c("genreInterest", {"genre": "Mystery"}, preset="love"),
                _c("hobbyInterest", {"hobby": "Chess"}, preset="like"),
            ]
        },
        members(genre("Mystery", "love"), hobby("Chess", "like")),
    ),
    ModelCase(
        "presets-swapped",
        "members who love Mystery and like Chess",
        {
            "conditions": [
                _c("genreInterest", {"genre": "Mystery"}, preset="like"),
                _c("hobbyInterest", {"hobby": "Chess"}, preset="love"),
            ]
        },
        Decline(),
    ),
    ModelCase(
        "excluded",
        "members who never love Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="love", exclude=True)]},
        members(EVERY, genre("Mystery", "love", exclude=True)),
    ),
    ModelCase(
        "excluded-at-default",
        "members who love Mystery but not Romance",
        {
            "conditions": [
                _c("genreInterest", {"genre": "Mystery"}, preset="love"),
                _c("genreInterest", {"genre": "Romance"}, exclude=True),
            ]
        },
        Decline(),
    ),
    ModelCase(
        "fixed-condition",
        "how many weekend readers",
        {"conditions": [_c("weekendReaders")], "read": "count"},
        count(WEEKEND),
    ),
    ModelCase(
        "fixed-with-interest",
        "weekend readers who love Mystery",
        {"conditions": [_c("weekendReaders"), _c("genreInterest", {"genre": "Mystery"}, preset="love")]},
        members(WEEKEND, genre("Mystery", "love")),
    ),
    ModelCase(
        "member-field",
        "members in the north",
        {"member_filters": [{"dimension": "market", "value": "Northland"}]},
        members(market("Northland")),
    ),
    ModelCase(
        "member-field-with-interest",
        "members in Northland who love Mystery",
        {
            "conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="love")],
            "member_filters": [{"dimension": "market", "value": "Northland"}],
        },
        members(market("Northland"), genre("Mystery", "love")),
    ),
    ModelCase(
        "stated-threshold",
        "members with a score over 0.9 for Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Mystery", "minScore": _number(0.9, "over 0.9", "gt")})]},
        members(genre("Mystery", 0.9)),
    ),
    ModelCase(
        "stated-threshold-fixed",
        "weekend readers with more than 6 visits",
        {"conditions": [_c("weekendReaders", {"minVisits": _number(6, "more than 6", "gt")})]},
        members(seg("weekendReaders", minVisits=6)),
    ),
    ModelCase(
        "stated-threshold-wrong-comparison",
        "members with a score of at least 0.9 for Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Mystery", "minScore": _number(0.9, "at least 0.9", "gte")})]},
        Decline(),
    ),
    ModelCase(
        "stated-threshold-dropped",
        "members with a score over 0.9 for Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"})]},
        Decline(),
    ),
    ModelCase(
        "age-threshold",
        "members aged over 40",
        {"conditions": [_c("ageOver", {"minAge": _number(40, "over 40", "gt")})]},
        members(seg("ageOver", minAge=40)),
    ),
    ModelCase(
        "age-threshold-out-of-bounds",
        "members aged over 140",
        {"conditions": [_c("ageOver", {"minAge": _number(140, "over 140", "gt")})]},
        Decline(),
    ),
    ModelCase(
        "metric-by-name", "total members", {"conditions": [_c("total_members")]}, measured("total_members", EVERY)
    ),
    # A reading that picks one of several definitions that say the question's term: nothing in the question picks it.
    ModelCase(
        "model-picks-one-of-three-metrics",
        "what is the mystery reader count",
        {"conditions": [_c("core_reader_count")]},
        Decline("does not say which", THREE),
        variant="three-metrics-one-synonym",
    ),
    ModelCase(
        "model-picks-one-of-two-segments",
        "how many members are mystery fans",
        {"conditions": [_c("looseFans")], "read": "count"},
        Decline("does not say which", TWO_FANS),
        variant="two-segments-one-synonym",
    ),
    ModelCase(
        "model-reads-the-term-as-a-value",
        "what is the mystery reader count",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"})], "read": "count"},
        Decline("does not say which", THREE),
        variant="three-metrics-one-synonym",
    ),
    ModelCase(
        "average-metric",
        "what is the average visits by plan",
        {"conditions": [_c("average_visits")], "group_by": "plan"},
        measured("average_visits", EVERY, by="plan"),
    ),
    ModelCase(
        "grouped",
        "how many members love Mystery by plan",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="love")], "read": "count", "group_by": "plan"},
        per("plan", genre("Mystery", "love")),
    ),
    ModelCase(
        "shared-value-without-a-word",
        "members who love Harbor",
        {"conditions": [_c("genreInterest", {"genre": "Harbor"}, preset="love")]},
        Decline(also=AMBIGUOUS),
    ),
    ModelCase(
        "shared-value-with-a-word",
        "members who love the genre Harbor",
        {"conditions": [_c("genreInterest", {"genre": "Harbor"}, preset="love")]},
        members(genre("Harbor", "love")),
    ),
    ModelCase(
        "shared-value-with-the-other-word",
        "members who love the topic Harbor",
        {"conditions": [_c("topicInterest", {"topic": "Harbor"}, preset="love")]},
        members(topic("Harbor", "love")),
    ),
    ModelCase(
        "value-of-another-class",
        "members who love Chess",
        {"conditions": [_c("genreInterest", {"genre": "Chess"}, preset="love")]},
        Decline(),
    ),
    ModelCase(
        "value-the-question-lacks",
        "members who love Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Poetry"}, preset="love")]},
        Decline(),
    ),
    ModelCase(
        "typo-value",
        "members who love Mystry",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="love")]},
        Decline(),
    ),
    ModelCase(
        "invented-segment",
        "members who love Mystery",
        {"conditions": [_c("moodInterest", {"genre": "Mystery"}, preset="love")]},
        Decline(),
    ),
    ModelCase(
        "invented-preset",
        "members who adore Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="adore")]},
        Decline(),
    ),
    ModelCase(
        "pronoun",
        "members who love it",
        {"conditions": [_c("topicInterest", {"topic": "It"}, preset="love")]},
        Decline(),
    ),
    ModelCase("model-declines", "members who love Mystery", {"decline": "not a question about members"}, Decline()),
    ModelCase(
        "unmapped-words",
        "members who love Mystery last week",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="love")], "unmapped": ["last week"]},
        Decline(),
    ),
    ModelCase(
        "no-universe-exclusion",
        "members who never love Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="love", exclude=True)]},
        Decline("universe|include|composition"),
        universe=False,
    ),
]


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("model", MODEL_CASES, ids=[m.name for m in MODEL_CASES])
async def test_the_grounder_answers_a_proposed_reading_only_when_the_catalog_confirms_it(
    model: ModelCase, reverse: bool, request: pytest.FixtureRequest
) -> None:
    if model.known:
        request.applymarker(pytest.mark.xfail(reason=model.known, strict=True))
    got = await resolve(
        model.question,
        universe=model.universe,
        reverse=reverse,
        matcher=LLMMatcher(_Proposes(model.intent)),
        variant=model.variant,
    )
    _check(model, got)


# The model reading over the catalog where a class word is also a value of another class (``CLASS_WORD_CASES``): a
# reading that binds the class word as that value is refused by the same rule the deterministic reading applies.
CLASS_WORD_MODEL_CASES = [
    ModelCase(
        "class-word-read-as-a-value",
        "how many members love the genre Mystery",
        {
            "conditions": [
                _c("topicInterest", {"topic": "Genres"}, preset="love"),
                _c("genreInterest", {"genre": "Mystery"}),
            ],
            "read": "count",
        },
        Decline("names a class"),
    ),
    ModelCase(
        "class-word-read-as-the-only-value",
        "how many members are interested in genre",
        {"conditions": [_c("topicInterest", {"topic": "Genres"}, preset="interested in")], "read": "count"},
        Decline("names a class"),
    ),
    ModelCase(
        "class-word-before-its-value",
        "how many members love the genre Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="love")], "read": "count"},
        count(genre("Mystery", "love")),
    ),
    ModelCase(
        "value-after-its-class-word",
        "members who love the topic Genres",
        {"conditions": [_c("topicInterest", {"topic": "Genres"}, preset="love")]},
        members(topic("Genres", "love")),
    ),
    ModelCase(
        "hobby-class-word-read-as-a-value",
        "members who love the publisher Quarry Hill",
        {
            "conditions": [
                _c("hobbyInterest", {"hobby": "Publisher"}, preset="love"),
                _c("publisherInterest", {"publisher": "Quarry Hill"}),
            ]
        },
        Decline("names a class"),
    ),
    ModelCase(
        "own-class-word-after",
        "members who love the Genres topic",
        {"conditions": [_c("topicInterest", {"topic": "Genres"}, preset="love")]},
        members(topic("Genres", "love")),
    ),
    ModelCase(
        "own-class-word-after-hobby",
        "members who love the Publisher hobby",
        {"conditions": [_c("hobbyInterest", {"hobby": "Publisher"}, preset="love")]},
        members(hobby("Publisher", "love")),
    ),
    ModelCase(
        "listed-class-word-value-dropped",
        "members who love Genres, Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="love")]},
        Decline(),
    ),
    ModelCase(
        "one-level-then-class-word",
        "members who love Quarry Hill and the topic Gardening",
        {
            "conditions": [
                _c("publisherInterest", {"publisher": "Quarry Hill"}, preset="love"),
                _c("topicInterest", {"topic": "Gardening"}),
            ]
        },
        Decline("intensity"),
    ),
    ModelCase(
        "one-level-comma-class-word",
        "members who love Quarry Hill, the topic Gardening",
        {
            "conditions": [
                _c("publisherInterest", {"publisher": "Quarry Hill"}, preset="love"),
                _c("topicInterest", {"topic": "Gardening"}),
            ]
        },
        Decline("intensity"),
    ),
    ModelCase(
        "one-level-two-values",
        "members who love Mystery and Poetry",
        {
            "conditions": [
                _c("genreInterest", {"genre": "Mystery"}, preset="love"),
                _c("genreInterest", {"genre": "Poetry"}),
            ]
        },
        Decline("intensity"),
    ),
    ModelCase(
        "each-its-level",
        "members who love Quarry Hill and love Gardening",
        {
            "conditions": [
                _c("publisherInterest", {"publisher": "Quarry Hill"}, preset="love"),
                _c("topicInterest", {"topic": "Gardening"}, preset="love"),
            ]
        },
        members(publisher("QuarryHill", "love"), topic("Gardening", "love")),
    ),
]


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("model", CLASS_WORD_MODEL_CASES, ids=[m.name for m in CLASS_WORD_MODEL_CASES])
async def test_the_grounder_refuses_a_class_word_read_as_a_value_and_one_level_over_a_list(
    model: ModelCase, reverse: bool
) -> None:
    got = await resolve(model.question, matrix=_class_word_views(reverse), matcher=LLMMatcher(_Proposes(model.intent)))
    _check(model, got)


# --- what a decline says: every entity tried, and why ----------------------------------------------------------------
# With ``subscriber`` the catalog has a second member-like entity whose only genre segment and only hobby segment take
# the member's values, so one question shapes over two entities.

BOTH_ORDERS = pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])


@BOTH_ORDERS
async def test_a_decline_for_the_named_entity_keeps_its_own_reason_first(reverse: bool) -> None:
    # "Harbor" is a genre and a topic for the member (ambiguous there); the subscriber's one genre segment takes it.
    got = await resolve("how many members love Harbor", subscriber=True, reverse=reverse)
    # The named entity's own reason is an ambiguity, so the decline is typed ambiguous.
    assert got.call is None and got.sent == [] and got.status == "ambiguous"
    named, *rest = got.reason.split("; ")
    assert named.startswith("the question names member, which did not shape it"), got.reason
    assert "member: 'harbor' names a Genre (genreInterest) and a Topic (topicInterest)" in got.reason
    assert "subscriber shaped it (count of subscriberGenre)" in got.reason
    # The named entity's own reason comes right after the sentence that names it, whatever the registration order.
    assert rest[0].startswith("member: 'harbor' names a Genre"), got.reason
    assert got.detail["named"] == "member" and [c["entity"] for c in got.detail["shaped"]] == ["subscriber"]


@BOTH_ORDERS
async def test_entities_that_shaped_a_question_naming_another_one_are_a_decline_not_an_ambiguity(
    reverse: bool,
) -> None:
    # "people" names the person entity, which has no hobby segment; member and subscriber both shape "love Chess".
    got = await resolve("how many people love Chess", subscriber=True, reverse=reverse)
    assert got.call is None and got.sent == [] and got.status == "declined", got.detail
    assert got.reason.startswith("the question names person, which did not shape it"), got.reason
    assert "person: unrecognised term 'chess'" in got.reason
    assert "member shaped it (count of hobbyInterest)" in got.reason
    assert "subscriber shaped it (count of subscriberHobby)" in got.reason
    assert got.detail["named"] == "person"
    assert sorted(c["entity"] for c in got.detail["shaped"]) == ["member", "subscriber"]


@BOTH_ORDERS
async def test_an_ambiguity_names_each_entity_and_the_call_it_shaped(reverse: bool) -> None:
    # No entity named: two entities shaped it, and the question does not say which.
    got = await resolve("who loves Chess", subscriber=True, reverse=reverse)
    assert got.call is None and got.sent == [] and got.status == "ambiguous"
    assert sorted(got.detail["entities"]) == ["member", "subscriber"]
    by_entity = {c["entity"]: c["call"] for c in got.detail["candidates"]}
    assert [s["segment"] for s in by_entity["member"]["segments"]] == ["hobbyInterest"]
    assert [s["segment"] for s in by_entity["subscriber"]["segments"]] == ["subscriberHobby"]
    assert "member shaped it (members of hobbyInterest)" in got.reason
    assert "the question does not say which" in got.reason and "person: unrecognised term 'chess'" in got.reason


@BOTH_ORDERS
async def test_an_entity_noun_inside_a_shaped_segment_phrase_does_not_name_that_entity(reverse: bool) -> None:
    # "longtime members" is the subscriber segment's synonym: its "members" names that segment, not the member entity.
    got = await resolve("how many longtime members love Chess", subscriber=True, reverse=reverse)
    assert got.call is not None, got.reason
    assert got.call["entity"] == "subscriber"
    assert sorted(s["segment"] for s in got.call["segments"]) == ["subscriberHobby", "subscriberLongtime"]


@BOTH_ORDERS
async def test_an_entity_noun_outside_the_shaped_segment_phrase_still_names_that_entity(reverse: bool) -> None:
    # The first "members" stands outside the synonym: the question asks for members too, which shaped nothing.
    got = await resolve("how many members and longtime members love Chess", subscriber=True, reverse=reverse)
    assert got.call is None and got.sent == [] and got.status == "declined", got.detail
    assert got.reason.startswith("the question names member, which did not shape it"), got.reason
    assert got.detail["named"] == "member"


@BOTH_ORDERS
async def test_a_one_word_segment_phrase_equal_to_an_entity_noun_still_names_that_entity(reverse: bool) -> None:
    # "readers" is a subscriber segment's one-word synonym and the member's subject noun: a collision, not a claim.
    got = await resolve(
        "how many readers are longtime members",
        subscriber=True,
        reverse=reverse,
    )
    assert got.call is None and got.sent == [] and got.status == "declined", got.detail
    assert got.reason.startswith("the question names member, which did not shape it"), got.reason


@BOTH_ORDERS
async def test_an_entity_noun_inside_a_shaped_segment_trigger_does_not_name_that_entity(reverse: bool) -> None:
    # "recruited members" is a subscriber segment's trigger: its "members" names that segment, not the member entity.
    got = await resolve(
        "how many recruited members are there",
        subscriber=True,
        reverse=reverse,
    )
    assert got.call is not None, got.reason
    assert got.call["entity"] == "subscriber"
    assert [s["segment"] for s in got.call["segments"]] == ["subscriberRecruiters"]


@BOTH_ORDERS
async def test_a_modifier_only_another_entity_defines_is_never_dropped_from_this_entitys_answer(reverse: bool) -> None:
    # "recruited members" is a trigger of a subscriber segment. The member's reading cannot say "recruited", so it
    # declines rather than answer "members who love Chess"; the subscriber says all of it, so it answers, both segments.
    got = await resolve("how many recruited members love Chess", subscriber=True, reverse=reverse)
    assert got.call is not None, got.reason
    assert got.call["entity"] == "subscriber"
    assert sorted(s["segment"] for s in got.call["segments"]) == ["subscriberHobby", "subscriberRecruiters"]


@BOTH_ORDERS
async def test_a_question_without_the_modifier_still_answers_on_the_member(reverse: bool) -> None:
    got = await resolve("how many members love Chess", subscriber=True, reverse=reverse)
    assert got.call is not None, got.reason
    assert got.call["entity"] == "member"
    assert [s["segment"] for s in got.call["segments"]] == ["hobbyInterest"]


@BOTH_ORDERS
async def test_a_modifier_no_entity_can_say_declines_instead_of_answering_without_it(reverse: bool) -> None:
    # "recruited people": only the phrase "recruited members" is the subscriber's, so no entity reads the whole
    # question, and answering any entity's "who love Chess" would drop the word.
    got = await resolve("how many recruited people love Chess", subscriber=True, reverse=reverse)
    assert got.call is None and got.sent == [] and got.status == "declined", got.detail
    assert "recruited" in got.reason


# Each says "recruited"/"referred"/"invited" in a place a word is easy to skip: before or after the noun, in a relative
# clause, after an auxiliary, in a coordination. No entity declares it, so none may answer without it.
DROPPED_MODIFIERS = [
    "how many members recruited love Chess",
    "how many members who were recruited love Chess",
    "how many members that were referred love Chess",
    "how many members who recruited love Chess",
    "how many members have been recruited and love Chess",
    "how many invited members love Chess",
    "how many recruited people love Chess",
]


@BOTH_ORDERS
@pytest.mark.parametrize("question", DROPPED_MODIFIERS)
async def test_a_verb_no_definition_declares_is_never_dropped_before_a_trigger(question: str, reverse: bool) -> None:
    got = await resolve(question, subscriber=True, reverse=reverse)
    assert got.call is None and got.sent == [] and got.status == "declined", f"answered {got.call}"
    assert "unrecognised predicate" in got.reason, got.reason


@BOTH_ORDERS
async def test_a_modifier_after_a_question_word_answers_on_the_entity_that_defines_it(reverse: bool) -> None:
    got = await resolve("which recruited members love Chess", subscriber=True, reverse=reverse)
    assert got.call is not None, got.reason
    assert got.call["entity"] == "subscriber"
    assert sorted(s["segment"] for s in got.call["segments"]) == ["subscriberHobby", "subscriberRecruiters"]


@BOTH_ORDERS
@pytest.mark.parametrize(
    "question",
    [
        "how many members love Chess",
        "how many members who love Chess",
        "how many members interested in Chess",
        "could you tell me how many members love Chess",  # a request verb frames the question
        "how many members who joined love Chess",  # a member verb restates membership (attribute_verbs)
    ],
)
async def test_a_question_whose_verbs_are_all_scaffolding_still_answers_on_the_member(
    question: str, reverse: bool
) -> None:
    got = await resolve(question, subscriber=True, reverse=reverse)
    assert got.call is not None, got.reason
    assert got.call["entity"] == "member"
    assert [s["segment"] for s in got.call["segments"]] == ["hobbyInterest"]


@BOTH_ORDERS
async def test_a_model_reading_that_reports_the_modifier_unmapped_declines_for_the_member(reverse: bool) -> None:
    # The model path: a model that says "recruited" is not expressible leaves the member without an answer.
    intent = {"conditions": [_c("hobbyInterest", {"hobby": "Chess"}, preset="love")], "unmapped": ["recruited"]}
    got = await resolve(
        "how many recruited members love Chess", subscriber=True, reverse=reverse, matcher=LLMMatcher(_Proposes(intent))
    )
    assert got.call is None and got.sent == [] and got.status == "declined", got.detail
    assert "recruited" in got.reason


@BOTH_ORDERS
async def test_the_cascade_answers_the_modifier_on_the_entity_that_defines_it(reverse: bool) -> None:
    # The cascade: the deterministic reading declines for the member (it cannot say "recruited") and the model, asked
    # next, reports it unmapped; the subscriber's deterministic reading says it all, so it answers.
    intent = {"conditions": [_c("hobbyInterest", {"hobby": "Chess"}, preset="love")], "unmapped": ["recruited"]}
    got = await resolve(
        "how many recruited members love Chess",
        subscriber=True,
        reverse=reverse,
        matcher=CascadeMatcher(SpacyMatcher(), LLMMatcher(_Proposes(intent))),
    )
    assert got.call is not None, got.reason
    assert got.call["entity"] == "subscriber"
    assert sorted(s["segment"] for s in got.call["segments"]) == ["subscriberHobby", "subscriberRecruiters"]


def test_a_decline_reason_caps_each_list_it_names(monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_serve.tier1.governed_route import named_list

    monkeypatch.setenv("TIER1_DECLINE_LIST_MAX", "2")
    assert named_list(["a", "b", "c", "d"]) == "a, b and 2 more"
    assert named_list(["a", "b"]) == "a, b"
    monkeypatch.delenv("TIER1_DECLINE_LIST_MAX")
    assert named_list([f"s{i}" for i in range(7)]) == "s0, s1, s2, s3, s4 and 2 more"


@BOTH_ORDERS
async def test_a_composer_refusal_detail_stays_out_of_the_public_reason(
    reverse: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The subscriber's call is refused by the composer with a detail naming a physical column.
    from coa_serve.tier1 import governed_route
    from coa_serve.tier1.metric_types import ComposeRefusal, RefusalReason

    real = governed_route.to_evaluate_call

    def refuse_subscriber(view: MatcherView, shaped: Any, **kw: Any) -> Any:
        if view.entity == "subscriber":
            return ComposeRefusal(
                RefusalReason.BAD_DEFINITION, "filter on 'sub_genre_cd' has neither a param nor a value"
            )
        return real(view, shaped, **kw)

    monkeypatch.setattr(governed_route, "to_evaluate_call", refuse_subscriber)
    client = route_client(lambda r: httpx.Response(500), API)
    tier1 = GovernedTier1(client, _Reader(_views(True, reverse, subscriber=True)), SpacyMatcher())  # type: ignore[arg-type]
    request = InvokeRequest(query="how many members love Harbor", namespace=NS, options={})
    outcome = await tier1.resolve(request, TOKEN, TraceCollector())
    assert outcome.response is None and outcome.decline is not None
    assert "sub_genre_cd" in outcome.decline["reason"]  # the schema-visible reason, as the trace gives it
    public = outcome.decline["public"]
    assert "sub_genre_cd" not in public and f"subscriber: {RefusalReason.BAD_DEFINITION}" in public
    assert "member: 'harbor' names a Genre (genreInterest) and a Topic (topicInterest)" in public


def test_a_long_decline_keeps_the_named_entitys_reason_whole_within_the_trace_cut() -> None:
    from coa_serve.models import MAX_TRACE_DETAIL_CHARS, TraceStep
    from coa_serve.tier1.governed_route import _Decline, _named_decline

    by_entity = {v.entity: v for v in _views(True, False, subscriber=True)}
    call = {"entity": "subscriber", "segments": [{"segment": "subscriberGenre"}], "read": "count"}
    calls = [(by_entity["subscriber"], call, "spacy")] * 9
    own = "'harbor' names a Genre and a Topic; " + "y" * 150
    declines = [_Decline("ticket", "x" * 900), _Decline("member", own), _Decline("person", "z" * 900)]
    detail, public = _named_decline("member", calls, declines)
    reason = detail["reason"]
    assert len(reason) <= MAX_TRACE_DETAIL_CHARS and public == reason
    # The client-facing trace keeps it uncut: the trace and a no-result answer give the same words.
    assert (
        TraceStep(step="t1.governed_match", status="declined", detail=detail).model_dump()["detail"]["reason"] == reason
    )
    # The sentence naming the entity and its own reason come first, whole, inside an error message cut at 500.
    message = "No tier generated a query for this question; nothing was executed (execute=false). Tier 1 declined: "
    assert (message + reason)[:500].find(f"the question names member, which did not shape it; member: {own}") > 0
    assert len(detail["shaped"]) == 5  # bounded by TIER1_DECLINE_LIST_MAX; the reason counts them all


def test_the_decline_list_cap_reads_zero_as_one_and_a_malformed_value_as_the_default_logging_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coa_serve import timeouts
    from coa_serve.tier1.governed_route import decline_list_max

    logged: list[str] = []
    monkeypatch.setattr(timeouts.logger, "warning", lambda event, **kw: logged.append(event))
    monkeypatch.setenv("TIER1_DECLINE_LIST_MAX", "0")
    assert decline_list_max() == 1
    monkeypatch.setenv("TIER1_DECLINE_LIST_MAX", "lots")
    assert [decline_list_max() for _ in range(3)] == [5, 5, 5]
    assert logged == ["count_setting_invalid"]


# --- one shared term, end to end: refused at save, declined at question time, said in the trace and the no-result ---


async def test_a_shared_term_is_refused_on_save_and_a_stored_one_declines_naming_both_in_trace_and_no_result() -> None:
    from coa_common.governed_model.refusals import ModelError

    from .tier1_matrix_fixtures import VARIANTS, catalog

    # Today's save-time check refuses the second segment that says "mystery fans", naming the first.
    cat = catalog()
    cat.create_segment(NS, VARIANTS["two-segments-one-synonym"].docs[0][1])
    with pytest.raises(ModelError, match="ambiguous_term") as refused:
        cat.create_segment(NS, VARIANTS["two-segments-one-synonym"].docs[1][1])
    assert all(w in str(refused.value) for w in ("looseFans", "tightFans", "'mystery fans'")), refused.value

    # A catalog an earlier build stored with both: the real governed route declines the question, naming both.
    client = route_client(lambda r: httpx.Response(500), API)
    matrix = _views(True, False, "two-segments-one-synonym")
    tier1 = GovernedTier1(client, _Reader(matrix), SpacyMatcher())  # type: ignore[arg-type]
    request = InvokeRequest(query="how many members are mystery fans", namespace=NS, options={})
    trace = TraceCollector()
    outcome = await tier1.resolve(request, TOKEN, trace)
    said = "'mystery fans' names 2 segments (looseFans, tightFans); the question does not say which"
    assert outcome.response is None and outcome.decline is not None
    assert said in outcome.decline["reason"] and said in outcome.decline["public"], outcome.decline
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    # The question names member, which reads it two ways; the ticket entity declines it plainly. The question is
    # ambiguous for the subject it names, and the member's own match step carries the same ambiguity.
    assert step.status == "ambiguous" and said in step.detail["reason"], step
    assert step.detail["ambiguity"]["code"] == "shared_phrase", step
    (member,) = [s for s in trace.steps if s.step == "t1.match" and s.detail["entity"] == "member"]
    assert member.status == "ambiguous" and member.detail["ambiguity"] == {
        "code": "shared_phrase",
        "term": "mystery fans",
        "candidates": ["looseFans", "tightFans"],
    }, member


# --- the counted noun, whatever the case of the question ------------------------------------------------------------

# spaCy reads some of these as one compound headed by the value ("Members Love Mystery": "Members" a compound of
# "Love", "Love" one of "Mystery"), so the noun counted stands inside the phrase, not at its head.
_FORMS = {"lower": str.lower, "title": str.title, "upper": str.upper, "period": lambda q: q.lower() + "."}


@BOTH_ORDERS
@pytest.mark.parametrize("form", list(_FORMS))
@pytest.mark.parametrize(
    ("question", "entity", "segment"),
    [("how many members love mystery", "member", "genreInterest"),
     ("how many members love poetry", "member", "genreInterest"),
     ("how many members love romance", "member", "genreInterest"),
     ("how many readers love poetry", "member", "genreInterest"),
     ("how many subscribers love mystery", "subscriber", "subscriberGenre")],
)  # fmt: skip
async def test_the_entity_the_counted_noun_names_answers_whatever_the_case(
    question: str, entity: str, segment: str, form: str, reverse: bool
) -> None:
    got = await resolve(_FORMS[form](question), subscriber=True, reverse=reverse)
    assert got.call is not None, got.reason
    assert got.call["entity"] == entity and [s["segment"] for s in got.call["segments"]] == [segment]


@BOTH_ORDERS
@pytest.mark.parametrize("form", list(_FORMS))
@pytest.mark.parametrize(
    "question",
    ["how many subscriber members love mystery",  # names both entities
     "how many clients love mystery"],  # names neither
)  # fmt: skip
async def test_a_counted_phrase_naming_both_entities_or_neither_never_answers_whatever_the_case(
    question: str, form: str, reverse: bool
) -> None:
    got = await resolve(_FORMS[form](question), subscriber=True, reverse=reverse)
    assert got.call is None and got.sent == [] and got.status in ("declined", "ambiguous"), got.detail


@BOTH_ORDERS
@pytest.mark.parametrize("form", list(_FORMS))
@pytest.mark.parametrize(
    "question",
    ["how many people members love mystery", "how many person members love mystery",
     "how many members and people love chess", "how many people and members love chess"],
)  # fmt: skip
async def test_an_entity_that_shaped_nothing_named_in_the_counted_phrase_declines_whatever_the_case(
    question: str, form: str, reverse: bool
) -> None:
    # Member and subscriber shape "love ..."; person shapes nothing, but the counted phrase names it beside "members".
    # Choosing the member would answer a question without the people in it.
    got = await resolve(_FORMS[form](question), subscriber=True, reverse=reverse)
    assert got.call is None and got.sent == [] and got.status == "declined", got.detail
    assert got.reason.startswith("the question names person, which did not shape it"), got.reason


@BOTH_ORDERS
@pytest.mark.parametrize("form", list(_FORMS))
@pytest.mark.parametrize(
    "question", ["how many members and subscribers love mystery", "how many subscribers and members love mystery"]
)
async def test_two_coordinated_entity_nouns_never_answer_on_one_of_them_whatever_the_case(
    question: str, form: str, reverse: bool
) -> None:
    # In title or upper case spaCy hangs the coordinated nouns on the value as a modifier ("Members" an nmod of
    # "Mystery"); both entities are still named, so neither answers alone.
    got = await resolve(_FORMS[form](question), subscriber=True, reverse=reverse)
    assert got.call is None and got.sent == [] and got.status == "declined", got.detail
    assert got.reason.startswith("the question names member, which did not shape it"), got.reason
