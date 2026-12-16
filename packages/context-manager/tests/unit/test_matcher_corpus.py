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
    soccerfans = FragmentMetric(
        name="soccerfans",
        filters=(Filter("m.segment", Op.EQ, value="soccerfan"),),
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
    return MetricRegistry(space, values).add(soccerfans).add(affinity).add(news, triggers=("news watchers",))


def _shape(r: ResolvedCall) -> dict:
    """Normalize a ResolvedCall to a plain structure for exact comparison."""
    return {
        "read": r.read.value,
        "group_by": r.group_by,
        "conditions": [(c.metric.name, c.polarity.value, dict(c.params)) for c in r.conditions],
    }


# Shorthands for the expected `conditions` entries.
def SM() -> tuple:  # noqa: N802 — terse table helper
    return ("soccerfans", "include", {})


def AFF(topic: str, threshold: str = "0.5", *, exclude: bool = False) -> tuple:  # noqa: N802
    return ("affinity_to", "exclude" if exclude else "include", {"threshold": threshold, "topic": topic})


def NEWS(*, exclude: bool = True) -> tuple:  # noqa: N802
    return ("news_watchers", "exclude" if exclude else "include", {})


# (sentence, expected) — expected is either a shape dict or {"decline": True}.
CASES: list[tuple[str, dict]] = [
    # --- counts / reads ---
    ("how many soccerfans interested in jazz", {"read": "count", "group_by": None, "conditions": [SM(), AFF("jazz")]}),
    ("count soccerfans interested in jazz", {"read": "count", "group_by": None, "conditions": [SM(), AFF("jazz")]}),
    ("number of soccerfans interested in jazz", {"read": "count", "group_by": None, "conditions": [SM(), AFF("jazz")]}),
    ("soccerfans interested in jazz", {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz")]}),
    ("show me soccerfans interested in jazz", {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz")]}),
    # --- punctuation / case / whitespace ---
    ("How many soccerfans interested in jazz?", {"read": "count", "group_by": None, "conditions": [SM(), AFF("jazz")]}),
    ("SOCCERFANS INTERESTED IN JAZZ", {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz")]}),
    ("soccerfans   interested  in   jazz", {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz")]}),
    # --- singular / filler / member-noun ---
    ("a soccerfan interested in jazz", {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz")]}),
    (
        "soccerfans who are interested in jazz",
        {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz")]},
    ),
    ("members interested in jazz", {"read": "members", "group_by": None, "conditions": [AFF("jazz")]}),
    ("how many customers interested in jazz", {"read": "count", "group_by": None, "conditions": [AFF("jazz")]}),
    # --- values ---
    (
        "soccerfans interested in classical music",
        {"read": "members", "group_by": None, "conditions": [SM(), AFF("classical music")]},
    ),
    ("soccerfans interested in rock", {"read": "members", "group_by": None, "conditions": [SM(), AFF("rock")]}),
    # --- presets ---
    (
        "how many soccerfans are fanatics about jazz",
        {"read": "count", "group_by": None, "conditions": [SM(), AFF("jazz", "0.8")]},
    ),
    # --- negation / exclusion synonyms ---
    (
        "soccerfans not interested in jazz",
        {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz", exclude=True)]},
    ),
    (
        "soccerfans interested in jazz but not news watchers",
        {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz"), NEWS()]},
    ),
    (
        "soccerfans interested in jazz excluding news watchers",
        {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz"), NEWS()]},
    ),
    (
        "soccerfans interested in jazz without news watchers",
        {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz"), NEWS()]},
    ),
    # --- group-by (implies count) + the full stack ---
    (
        "soccerfans interested in jazz by region",
        {"read": "count", "group_by": "region", "conditions": [SM(), AFF("jazz")]},
    ),
    (
        "how many soccerfans are fanatics about jazz but not news watchers by region",
        {"read": "count", "group_by": "region", "conditions": [SM(), AFF("jazz", "0.8"), NEWS()]},
    ),
    # --- multi-condition, same metric twice ---
    (
        "soccerfans interested in jazz and interested in rock",
        {"read": "members", "group_by": None, "conditions": [SM(), AFF("jazz"), AFF("rock")]},
    ),
    # --- declines (out of scope, by design) ---
    ("soccerfans interested in jazz or rock", {"decline": True}),
    ("top 10 soccerfans interested in jazz", {"decline": True}),
    ("soccerfans more interested in jazz than rock", {"decline": True}),
    ("soccerfans interested in jazz and rock", {"decline": True}),  # elided predicate
    ("soccerfans that like jazz", {"decline": True}),  # unregistered synonym
    ("widgets shipped last quarter", {"decline": True}),  # unknown metric
    ("soccerfans interested in", {"decline": True}),  # value expected, none
    ("", {"decline": True}),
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

_SUBJECTS = ["soccerfans", "a soccerfan", "members", "people", "customers"]
_VALUES = ["jazz", "rock", "opera", "classical music"]
_RESOLVE_TEMPLATES = [
    "{s} interested in {v}",
    "how many {s} interested in {v}",
    "count {s} interested in {v}",
    "show me {s} interested in {v}",
    "{s} fanatics about {v}",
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
