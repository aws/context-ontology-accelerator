# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression gate: the four blind PulseFit question batches.

The questions were written by independent agents from the schema alone (they never saw the
matcher) and graded for silent failures; see ``fragment-metrics-poc.md``. This pins the
outcome so a matcher change that loses coverage or produces SQL that doesn't parse fails
here, instead of being noticed by re-running scripts by hand.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlglot
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match
from coa_serve.tier1.metric_types import (
    ComposeOk,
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
from coa_serve.tier1.values import MappingValueResolver

pytestmark = pytest.mark.unit

_FIXTURES = Path(__file__).parent / "fixtures" / "blind_pulsefit"

# Members table with member-level attributes; activity/studio_city are workout facts (a
# join), coach_name a follow fact (a join). studio_city is a dimension reached through the
# workouts join.
_SPACE = MemberSpace(
    source_table="members",
    member_key="m.id",
    dimensions={
        "country": "m.country",
        "plan": "m.plan",
        "signup_year": "m.signup_year",
        "age": "m.age",
        "gender": "m.gender",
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
_FOLLOWS_COACH = FragmentMetric(
    name="follows_coach",
    joins=(Join("coaches", "c", (JoinOn("c.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("c.coach_name", Op.EQ, param="coach"),),
    parameters={"coach": MetricParameter("coach", ParamType.ENTITY, entity_class="coach")},
    presets={"follows": {}},
)
_VALUES = {
    **dict.fromkeys(("running", "cycling", "yoga", "hiit", "swimming", "strength", "pilates", "boxing"), "activity"),
    **dict.fromkeys(("london", "berlin", "paris", "toronto", "mumbai", "sydney", "nyc", "la"), "studio_city"),
    **dict.fromkeys(("us", "uk", "germany", "france", "canada", "australia", "india"), "country"),
    **dict.fromkeys(("basic", "plus", "elite"), "plan"),
    **dict.fromkeys(("2020", "2021", "2022", "2023", "2024"), "signup_year"),
    **dict.fromkeys(("male", "female", "men", "women", "m", "f"), "gender"),
    **dict.fromkeys(("alex", "jordan", "sam", "riley", "casey", "morgan"), "coach"),
}
# altLabels the A-Box would carry: demonyms and agentive nouns.
_SYNONYMS = {
    "american": "us",
    "british": "uk",
    "german": "germany",
    "french": "france",
    "canadian": "canada",
    "australian": "australia",
    "indian": "india",
    "brit": "uk",
    "brits": "uk",
    "strength training": "strength",
    "cyclist": "cycling",
    "cyclists": "cycling",
    "runner": "running",
    "runners": "running",
    "swimmer": "swimming",
    "swimmers": "swimming",
    "boxer": "boxing",
    "boxers": "boxing",
    "yogi": "yoga",
    "yogis": "yoga",
}


def _registry() -> MetricRegistry:
    registry = MetricRegistry(_SPACE, MappingValueResolver(_VALUES, _SYNONYMS))
    registry.add(_DOES_ACTIVITY, triggers=("does", "do", "logs", "log", "practices", "practice", "takes", "take"))
    registry.add(_FOLLOWS_COACH, triggers=("follows", "follow", "following", "coached by"))
    return registry


def _questions(batch: str) -> list[str]:
    lines = (_FIXTURES / f"{batch}.txt").read_text().splitlines()
    return [ln.split(".", 1)[1].strip() for ln in lines if ln.strip() and ln.split(".", 1)[0].strip().isdigit()]


@pytest.mark.parametrize(
    "batch,resolved",
    # 2026-10-16: 7 fewer (21/14/15/9) — bare-number ranges ("members over 40") and the
    # "N years old" idiom no longer bind; a range must name its dimension ("aged over 40").
    # 2026-10-21: batch3 15 -> 14 — "per studio_city, how many members TRAIN there" declines: an
    # unknown verb nothing confirms is no longer dropped ("how much did each country SPEND").
    # 2026-10-27: batch4 9 -> 8 — "male members who do both running and cycling, grouped by studio
    # city" declines: the group joined every workout's city, not the city of the running or cycling.
    # The composer refuses it (the matcher still shapes it), so the pin counts composed answers.
    # 2026-11-18: batch1 21 -> 20, batch2 14 -> 13 — "us members on plus plan ..." and "cyclists in berlin, plus plan"
    # decline: "us" (a pronoun) and "plus" (a conjunction) are the question's grammar as the model tags them, and
    # such a word alone is no value, even when a stored value is spelled so (the fixture's plan "plus").
    [("batch1", 20), ("batch2", 13), ("batch3", 14), ("batch4", 8)],
)
def test_blind_batch_coverage_and_valid_sql(batch: str, resolved: int) -> None:
    registry = _registry()
    results = [match(q, registry) for q in _questions(batch)]
    composed = [compose(r) for r in results if isinstance(r, ResolvedCall)]
    answered = [c for c in composed if isinstance(c, ComposeOk)]
    assert len(answered) == resolved, f"{batch}: answer count changed — re-grade before updating the pin"
    for c in answered:
        assert len(sqlglot.parse(c.sql, read="trino")) == 1


def test_negated_fact_keeps_its_trailing_qualifier_on_the_same_row() -> None:
    # Was: NOT EXISTS(any workout) AND EXISTS(workout in mumbai) — always zero.
    call = match("count members who never logged a workout in mumbai", _registry())
    assert isinstance(call, ResolvedCall), call
    (cond,) = call.conditions
    assert cond.polarity.name == "EXCLUDE"
    assert ("wa.studio_city", "mumbai") in [(f.column, f.value) for f in cond.metric.filters]


def test_until_is_an_inclusive_upper_bound() -> None:
    call = match("members who signed up until 2022", _registry())
    assert isinstance(call, ResolvedCall), call
    (f,) = [f for c in call.conditions for f in c.metric.filters]
    assert (f.column, f.op, f.value) == ("m.signup_year", Op.LTE, 2022)


@pytest.mark.parametrize(
    "sentence",
    [
        "young members",  # was: every member (the age-unit words were filler anywhere)
        "old members",
        "members aged 25 and aged 30",  # was: age = 25 AND age = 30 (always empty)
    ],
)
def test_unsatisfiable_or_vague_age_phrases_decline(sentence: str) -> None:
    assert not isinstance(match(sentence, _registry()), ResolvedCall)


def test_years_old_idiom_no_longer_binds_age() -> None:
    # It assumed the numeric dimension is age; "aged 30" (naming the dimension) still binds.
    assert not isinstance(match("members 30 years old", _registry()), ResolvedCall)
    call = match("members aged 30", _registry())
    assert isinstance(call, ResolvedCall), call
    assert [(f.column, f.value) for c in call.conditions for f in c.metric.filters] == [("m.age", 30)]
