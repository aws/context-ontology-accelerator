# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Data-driven + generative matcher verification.

Two independent checks so correctness is asserted in code, not in prose:

- ``CASES`` is an explicit (sentence -> exact expected outcome) table. Each row is a
  readable assertion of precisely what the matcher must produce or decline.
- ``test_generated_*`` build sentences combinatorially from templates (not hand
  picked) and assert invariants: a supported sentence resolves and composes to SQL
  that sqlglot parses; an out-of-scope template declines.
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.tier1.composer.sql.composer import ComposeOk, compose
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.values import SetValueResolver

pytestmark = pytest.mark.unit


def _registry() -> MetricRegistry:
    space = MemberSpace(
        source_table="members", member_key="m.id", dimensions={"region": "m.region"}, subject=("customers",)
    )
    soccermoms = FragmentMetric(
        name="soccermoms",
        filters=(Filter("m.segment", Op.EQ, value="soccermom"),),
    )
    affinity = FragmentMetric(
        name="affinity_to",
        joins=(Join("affinities", "a", (JoinOn("a.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("a.topic_id", Op.EQ, param="topic"), Filter("a.score", Op.GT, param="threshold")),
        parameters={
            "topic": MetricParameter("topic", ParamType.ENTITY),
            "threshold": MetricParameter("threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1),
        },
        presets={"interested in": {"threshold": "0.5"}, "fanatics": {"threshold": "0.8"}},
    )
    news = FragmentMetric(
        name="news_watchers",
        joins=(Join("views", "v", (JoinOn("v.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("v.genre", Op.EQ, value="news"),),
    )
    values = SetValueResolver({"jazz", "rock", "opera", "classical music"})
    return MetricRegistry(space, values).add(soccermoms).add(affinity).add(news, triggers=("news watchers",))


def _shape(r: ResolvedCall) -> dict:
    """Normalize a ResolvedCall to a plain structure for exact comparison."""
    return {
        "read": r.read.value,
        "group_by": r.group_by,
        "conditions": [(c.metric.name, c.polarity.value, dict(c.params)) for c in r.conditions],
    }


SM = ("soccermoms", "include", {})
NO_NEWS = ("news_watchers", "exclude", {})
DECLINE = {"decline": True}


def _aff(topic: str, threshold: str = "0.5", *, exclude: bool = False) -> tuple:
    return ("affinity_to", "exclude" if exclude else "include", {"threshold": threshold, "topic": topic})


def _count(*conditions: tuple, group_by: str | None = None) -> dict:
    return {"read": "count", "group_by": group_by, "conditions": list(conditions)}


def _members(*conditions: tuple) -> dict:
    return {"read": "members", "group_by": None, "conditions": list(conditions)}


# (sentence, expected) — expected is either a shape dict or DECLINE.
CASES: list[tuple[str, dict]] = [
    # --- counts / reads ---
    ("how many soccermoms interested in jazz", _count(SM, _aff("jazz"))),
    ("count soccermoms interested in jazz", _count(SM, _aff("jazz"))),
    ("number of soccermoms interested in jazz", _count(SM, _aff("jazz"))),
    ("soccermoms interested in jazz", _members(SM, _aff("jazz"))),
    ("show me soccermoms interested in jazz", _members(SM, _aff("jazz"))),
    # --- punctuation / case / whitespace ---
    ("How many soccermoms interested in jazz?", _count(SM, _aff("jazz"))),
    ("SOCCERMOMS INTERESTED IN JAZZ", _members(SM, _aff("jazz"))),
    ("soccermoms   interested  in   jazz", _members(SM, _aff("jazz"))),
    # --- singular / filler / member-noun ---
    ("a soccermom interested in jazz", _members(SM, _aff("jazz"))),
    ("soccermoms who are interested in jazz", _members(SM, _aff("jazz"))),
    ("members interested in jazz", _members(_aff("jazz"))),
    ("how many customers interested in jazz", _count(_aff("jazz"))),
    # --- values ---
    ("soccermoms interested in classical music", _members(SM, _aff("classical music"))),
    ("soccermoms interested in rock", _members(SM, _aff("rock"))),
    # --- presets ---
    # "about" is in none of the base lists, so it declines rather than being skipped.
    ("how many soccermoms are fanatics about jazz", DECLINE),
    # --- negation / exclusion synonyms ---
    ("soccermoms not interested in jazz", _members(SM, _aff("jazz", exclude=True))),
    ("soccermoms interested in jazz but not news watchers", _members(SM, _aff("jazz"), NO_NEWS)),
    ("soccermoms interested in jazz excluding news watchers", _members(SM, _aff("jazz"), NO_NEWS)),
    ("soccermoms interested in jazz without news watchers", _members(SM, _aff("jazz"), NO_NEWS)),
    # --- group-by (implies count) + the full stack ---
    ("soccermoms interested in jazz by region", _count(SM, _aff("jazz"), group_by="region")),
    ("how many soccermoms are fanatics about jazz but not news watchers by region", DECLINE),  # "about", as above
    # --- multi-condition, same metric twice ---
    ("soccermoms interested in jazz and interested in rock", _members(SM, _aff("jazz"), _aff("rock"))),
    # --- declines (out of scope, by design) ---
    ("soccermoms interested in jazz or rock", DECLINE),
    ("top 10 soccermoms interested in jazz", DECLINE),
    ("soccermoms more interested in jazz than rock", DECLINE),
    ("soccermoms interested in jazz and rock", DECLINE),  # elided predicate
    ("soccermoms that like jazz", DECLINE),  # unregistered synonym
    ("widgets shipped last quarter", DECLINE),  # unknown metric
    ("soccermoms interested in", DECLINE),  # value expected, none
    ("", DECLINE),
]


@pytest.mark.parametrize("sentence,expected", CASES, ids=[c[0] or "<empty>" for c in CASES])
def test_matcher_corpus(sentence: str, expected: dict) -> None:
    result = match(sentence, _registry())
    if expected.get("decline"):
        assert isinstance(result, MatchDecline), f"expected decline, got {result!r}"
    else:
        assert isinstance(result, ResolvedCall), f"expected resolve, got {result!r}"
        assert _shape(result) == expected


# ── Generative: templates × values, assert invariants (not hand-picked) ─────

_SUBJECTS = ["soccermoms", "a soccermom", "members", "people", "customers"]
_VALUES = ["jazz", "rock", "opera", "classical music"]
_RESOLVE_TEMPLATES = [
    "{s} interested in {v}",
    "how many {s} interested in {v}",
    "count {s} interested in {v}",
    "show me {s} interested in {v}",
    "{s} interested in {v} by region",
    "{s} interested in {v} but not news watchers",
]


@pytest.mark.parametrize("tmpl", _RESOLVE_TEMPLATES)
@pytest.mark.parametrize("subject", _SUBJECTS)
@pytest.mark.parametrize("value", _VALUES)
def test_generated_sentences_resolve_and_compose(tmpl: str, subject: str, value: str) -> None:
    sentence = tmpl.format(s=subject, v=value)
    result = match(sentence, _registry())
    assert isinstance(result, ResolvedCall), f"{sentence!r} -> {result!r}"
    # the value reached the affinity's topic parameter intact
    aff = next(c for c in result.conditions if c.metric.name == "affinity_to")
    assert aff.params["topic"] == value
    composed = compose(result)
    assert isinstance(composed, ComposeOk), f"{sentence!r} -> {composed!r}"
    assert len(sqlglot.parse(composed.sql, read="trino")) == 1


# "about" is in none of the base lists: the matcher declines it rather than skip it.
_UNREAD_TEMPLATES = ["{s} fanatics about {v}"]


@pytest.mark.parametrize("tmpl", _UNREAD_TEMPLATES)
@pytest.mark.parametrize("subject", _SUBJECTS)
@pytest.mark.parametrize("value", _VALUES)
def test_generated_sentences_with_an_unlisted_word_decline(tmpl: str, subject: str, value: str) -> None:
    sentence = tmpl.format(s=subject, v=value)
    assert isinstance(match(sentence, _registry()), MatchDecline), f"{sentence!r} should decline"


_DECLINE_TEMPLATES = [
    "{s} interested in {v} or something else",
    "top {s} interested in {v}",
    "{s} more interested in {v} than news",
    "{s} vibing with {v}",  # unregistered synonym -> unrecognised token
]


@pytest.mark.parametrize("tmpl", _DECLINE_TEMPLATES)
@pytest.mark.parametrize("subject", _SUBJECTS)
@pytest.mark.parametrize("value", ["jazz", "opera"])
def test_generated_out_of_scope_declines(tmpl: str, subject: str, value: str) -> None:
    sentence = tmpl.format(s=subject, v=value)
    assert isinstance(match(sentence, _registry()), MatchDecline), f"{sentence!r} should decline"
