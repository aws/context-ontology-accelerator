# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the minimal deterministic matcher (Part C PoC)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
import sqlglot
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.matcher import MatchDecline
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
    Read,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.values import MappingValueResolver, SetValueResolver

pytestmark = pytest.mark.unit


def _declines(sentence: str, registry: MetricRegistry, reason: str) -> None:
    r = match(sentence, registry)
    assert isinstance(r, MatchDecline) and r.reason == reason, r


def _resolves(sentence: str, registry: MetricRegistry) -> ResolvedCall:
    r = match(sentence, registry)
    assert isinstance(r, ResolvedCall), (sentence, r)
    return r


def _conds(r: ResolvedCall) -> list[tuple[str, str, dict]]:
    return [(c.metric.name, c.polarity.value, dict(c.params)) for c in r.conditions]


def _filters(r: ResolvedCall) -> list[tuple[str, Op, object]]:
    return [(f.column, f.op, f.value) for c in r.conditions for f in c.metric.filters]


def _sql(r: ResolvedCall | MatchDecline) -> str:
    composed = compose(r)
    assert isinstance(composed, ComposeOk), composed
    assert len(sqlglot.parse(composed.sql, read="trino")) == 1
    return composed.sql


def _inc(name: str, **params: str) -> tuple[str, str, dict]:
    return (name, "include", params)


def _exc(name: str, **params: str) -> tuple[str, str, dict]:
    return (name, "exclude", params)


def _space(*dims: str, **kw: Any) -> MemberSpace:
    return MemberSpace(source_table="m", member_key="m.id", dimensions={d: f"m.{d}" for d in dims}, **kw)


def _reg(
    space: MemberSpace,
    values: dict[str, str] | None = None,
    *metrics: FragmentMetric,
    synonyms: dict[str, str] | None = None,
    triggers: tuple[str, ...] = (),
) -> MetricRegistry:
    resolver = SetValueResolver(set()) if values is None else MappingValueResolver(values, synonyms or {})
    reg = MetricRegistry(space, resolver)
    for metric in metrics:
        reg.add(metric, triggers=triggers)
    return reg


def _fact(
    name: str,
    table: str,
    alias: str,
    column: str,
    cls: str,
    *,
    param: str = "",
    on: str = "member_id",
    key: str = "m.id",
) -> FragmentMetric:
    """A one-to-many fact whose single filter takes an entity value of class ``cls``."""
    param = param or cls
    return FragmentMetric(
        name=name,
        joins=(Join(table, alias, (JoinOn(f"{alias}.{on}", key),), Relationship.ONE_TO_MANY),),
        filters=(Filter(f"{alias}.{column}", Op.EQ, param=param),),
        parameters={param: MetricParameter(param, ParamType.ENTITY, entity_class=cls)},
    )


_DOES = _fact("does_activity", "workouts", "wa", "activity", "activity")


def _registry() -> MetricRegistry:
    space = MemberSpace(
        source_table="members", member_key="m.id", dimensions={"region": "m.region"}, subject=("customers",)
    )
    soccermoms = FragmentMetric(
        name="soccermoms",
        filters=(Filter(column="m.segment", op=Op.EQ, value="soccermom"),),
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


def _age_registry() -> MetricRegistry:
    return _reg(_space("age", numeric=("age",), subject=("customers",)))


def _year_age_registry() -> MetricRegistry:
    years = dict.fromkeys(("2020", "2021", "2022", "2023"), "signup_year")
    return _reg(_space("age", "signup_year", numeric=("age",), subject=("members",)), years)


def _spend_registry(dim: str) -> MetricRegistry:
    return _reg(
        MemberSpace(
            source_table="c", member_key="c.id", dimensions={dim: f"c.{dim}"}, subject=("customers",), numeric=(dim,)
        )
    )


def _policy_registry() -> MetricRegistry:
    dims = {"premium": "pol.premium", "age": "pol.age"}
    return _reg(MemberSpace("policy", "pol.id", dims, numeric=("premium", "age"), subject=("policies",)), {})


def _coach_registry() -> MetricRegistry:
    follows = _fact("follows_coach", "coaches", "c", "coach_name", "coach")
    values = {"alex": "coach", "us": "country"}
    return _reg(_space("country", subject=("members",)), values, follows, triggers=("follow", "follows", "following"))


def _classed_registry() -> MetricRegistry:
    listens = replace(_fact("listens_to", "plays", "p", "genre", "genre", on="mid"), presets={"play": {}})
    fan = replace(_fact("fan_of", "plays", "pa", "artist", "artist", on="mid"), presets={"fan of": {}})
    return _reg(_space("country"), {"jazz": "genre", "drake": "artist", "us": "country"}, listens, fan)


def _fanatics_registry() -> MetricRegistry:
    genre = FragmentMetric(
        name="listens_to",
        joins=(Join("plays", "p", (JoinOn("p.mid", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("p.genre", Op.EQ, param="genre"), Filter("p.score", Op.GT, param="threshold")),
        parameters={
            "genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre"),
            "threshold": MetricParameter("threshold", ParamType.NUMBER, default="0.5"),
        },
        presets={"fanatics about": {"threshold": "0.9"}},
    )
    fan = _fact("fan_of", "plays", "pa", "artist", "artist", on="mid")
    return _reg(_space(), {"drake": "artist"}, genre, fan)


def _activity_registry() -> MetricRegistry:
    # studio_city is a dimension on the workouts join, not the member row.
    space = MemberSpace(
        source_table="members",
        member_key="m.id",
        dimensions={"plan": "m.plan", "country": "m.country", "studio_city": "w.studio_city"},
        dimension_joins={
            "studio_city": Join("workouts", "w", (JoinOn("w.member_id", "m.id"),), Relationship.ONE_TO_MANY)
        },
        subject=("members", "member"),
    )
    values = {
        **dict.fromkeys(("yoga", "boxing"), "activity"),
        **dict.fromkeys(("london", "nyc"), "studio_city"),
        **dict.fromkeys(("us", "uk"), "country"),
        **dict.fromkeys(("elite", "plus"), "plan"),
    }
    return _reg(space, values, _DOES, triggers=("do", "does", "logs"))


def _training_registry() -> MetricRegistry:
    space = MemberSpace(source_table="members", member_key="m.id", subject=("members",))
    synonyms = {"strength training": "strength"}
    return _reg(space, {"strength": "activity"}, _DOES, synonyms=synonyms, triggers=("do", "does"))


def _category_registry() -> MetricRegistry:
    space = MemberSpace(
        source_table="customers", member_key="c.id", dimensions={"country": "c.country"}, subject=("customers",)
    )
    ordered = FragmentMetric(
        name="ordered_category",
        joins=(
            Join("orders", "o", (JoinOn("o.cid", "c.id"),), Relationship.ONE_TO_MANY),
            Join("products", "p", (JoinOn("p.oid", "o.id"),), Relationship.ONE_TO_MANY),
        ),
        filters=(Filter("p.category", Op.EQ, param="category"),),
        parameters={"category": MetricParameter("category", ParamType.ENTITY, entity_class="category")},
    )
    values = {"beverages": "category", "seafood": "category", "usa": "country"}
    # The author declares the predicate ("order"); inflections match through the lemma.
    return _reg(space, values, ordered, triggers=("order",))


def _filler_registry() -> MetricRegistry:
    return _reg(
        _space("grade", "region", "plan", "country", subject=("members",)),
        {"A": "grade", "All": "region", "Premium": "plan", "plus": "plan", "us": "country"},
        synonyms={"a": "A", "all": "All", "premium": "Premium"},
    )


def _customer_space(**kw: Any) -> MemberSpace:
    return MemberSpace(source_table="c", member_key="c.id", subject=("customers",), **kw)


def _bought() -> FragmentMetric:
    return _fact("bought_category", "items", "i", "category", "category", on="cid", key="c.id")


_SM = _inc("soccermoms")
_NO_NEWS = _exc("news_watchers")


def _aff(topic: str, threshold: str = "0.5") -> tuple[str, str, dict]:
    return _inc("affinity_to", threshold=threshold, topic=topic)


def _count(*conditions: tuple, by: str | None = None) -> tuple[Read, str | None, list]:
    return (Read.COUNT, by, list(conditions))


def _members(*conditions: tuple) -> tuple[Read, str | None, list]:
    return (Read.MEMBERS, None, list(conditions))


@pytest.mark.parametrize(
    "sentence,registry,expected",
    [
        ("how many soccermoms interested in jazz", _registry(), _count(_SM, _aff("jazz"))),
        ("soccermoms interested in rock", _registry(), _members(_SM, _aff("rock"))),
        ("soccermoms interested in jazz but not news watchers", _registry(), _members(_SM, _aff("jazz"), _NO_NEWS)),
        ("soccermoms interested in jazz by region", _registry(), _count(_SM, _aff("jazz"), by="region")),
        ("How many soccermoms interested in jazz?", _registry(), _count(_SM, _aff("jazz"))),  # not "jazz?"
        ("count soccermoms interested in jazz", _registry(), _count(_SM, _aff("jazz"))),
        ("a soccermom interested in jazz", _registry(), _members(_SM, _aff("jazz"))),
        ("show me the soccermoms who are interested in jazz", _registry(), _members(_SM, _aff("jazz"))),
        ("soccermoms interested in classical music", _registry(), _members(_SM, _aff("classical music"))),
        *[
            (f"{subject} interested in jazz", _registry(), _members(_aff("jazz")))
            for subject in ("members", "people", "customers")
        ],
        *[
            (f"soccermoms interested in jazz {word} news watchers", _registry(), _members(_SM, _aff("jazz"), _NO_NEWS))
            for word in ("excluding", "without", "except")
        ],
        ("how many customers do we have in total", _registry(), _count()),
        ("show me all customers", _registry(), _members()),
        # spaCy mis-tags a sentence-initial "Show" as non-VERB; it is still scaffolding.
        ("show elite members", _activity_registry(), _members(_inc("attr:plan"))),
        # "drake" is an artist: re-route to fan_of, never p.genre='drake'.
        ("how many play drake", _classed_registry(), _count(_inc("fan_of", artist="drake"))),
        ("members who play jazz - how many", _classed_registry(), _count(_inc("listens_to", genre="jazz"))),
        ("breakdown of members by signup year", _reg(_space("signup_year")), _count(by="signup_year")),
        # trailing "country" restates "us"
        (
            "how many members in us country who play jazz",
            _classed_registry(),
            _count(_inc("attr:country"), _inc("listens_to", genre="jazz")),
        ),
        # auxiliary "do" is not the activity trigger
        (
            "how many elite members do we have in the us",
            _activity_registry(),
            _count(_inc("attr:plan"), _inc("attr:country")),
        ),
        ("members who do yoga", _activity_registry(), _members(_inc("does_activity", activity="yoga"))),
        # "plus" (CCONJ) and "us" (PRON) are known A-Box values
        ("us members on plus plan", _activity_registry(), _members(_inc("attr:country"), _inc("attr:plan"))),
        # two activities are separate workout rows, not a same-attribute conflict
        (
            "members who do yoga and boxing",
            _activity_registry(),
            _members(_inc("does_activity", activity="yoga"), _inc("does_activity", activity="boxing")),
        ),
        ("count elite members per country", _activity_registry(), _count(_inc("attr:plan"), by="country")),
        (
            "how many cyclists",
            _reg(_space(subject=("members",)), {"cycling": "activity"}, _DOES, synonyms={"cyclists": "cycling"}),
            _count(_inc("does_activity", activity="cycling")),
        ),
        # "ppl" is a generic member subject
        (
            "pilates ppl",
            _reg(_space(subject=("members",)), {"pilates": "activity"}, _DOES),
            _members(_inc("does_activity", activity="pilates")),
        ),
        # "training" is part of the altLabel "strength training"
        (
            "members who do strength training",
            _training_registry(),
            _members(_inc("does_activity", activity="strength")),
        ),
        # "did not ORDER seafood" excludes seafood, never "has no orders at all"
        (
            "how many customers in the usa did not order seafood",
            _category_registry(),
            _count(_inc("attr:country"), _exc("ordered_category", category="seafood")),
        ),
        (
            "how many customers ordered beverages and seafood",
            _category_registry(),
            _count(_inc("ordered_category", category="beverages"), _inc("ordered_category", category="seafood")),
        ),
    ],
)
def test_resolves_to(sentence: str, registry: MetricRegistry, expected: tuple) -> None:
    r = _resolves(sentence, registry)
    assert (r.read, r.group_by, _conds(r)) == expected


@pytest.mark.parametrize(
    "sentence,registry,expected",
    [
        ("how many customers aged under 25", _age_registry(), [("m.age", Op.LT, 25)]),
        ("customers age over 40", _age_registry(), [("m.age", Op.GT, 40)]),
        ("customers aged more than 2", _age_registry(), [("m.age", Op.GT, 2)]),
        ("customers aged at least 18", _age_registry(), [("m.age", Op.GTE, 18)]),
        ("customers aged between 18 and 24", _age_registry(), [("m.age", Op.GTE, 18), ("m.age", Op.LTE, 24)]),
        ("customers aged 25 to 34", _age_registry(), [("m.age", Op.GTE, 25), ("m.age", Op.LTE, 34)]),
        ("members age 25 exactly", _age_registry(), [("m.age", Op.EQ, 25)]),
        ("members age 35", _age_registry(), [("m.age", Op.EQ, 35)]),  # a lone number after "age" is exact
        ("members aged between 18 and 34", _year_age_registry(), [("m.age", Op.GTE, 18), ("m.age", Op.LTE, 34)]),
        # a declared numeric dimension named before its range is a lead-in that picks the column
        ("members have a premium plan", _filler_registry(), [("m.plan", Op.EQ, "Premium")]),  # "a" is not grade='A'
        ("show all members", _filler_registry(), []),  # "all" is not region='All'
        ("us members on plus plan", _filler_registry(), [("m.country", Op.EQ, "us"), ("m.plan", Op.EQ, "plus")]),
        # a demonym binds the canonical value
        (
            "how many french members",
            _reg(_space("country"), {"france": "country"}, synonyms={"french": "france"}),
            [("m.country", Op.EQ, "france")],
        ),
        # the known part before the hyphen binds, consuming the whole token
        ("how many free-plan members", _reg(_space("plan"), {"free": "plan"}), [("m.plan", Op.EQ, "free")]),
    ],
)
def test_binds_filters(sentence: str, registry: MetricRegistry, expected: list) -> None:
    assert _filters(_resolves(sentence, registry)) == expected  # values are real ints, not strings


@pytest.mark.parametrize(
    "sentence,registry,expected",
    [
        # no coach named, but "coach" restates the fact: has ANY coach (join kept, value filter dropped)
        (
            "how many members follow a coach at all",
            _coach_registry(),
            _count(("follows_coach:any", "include", [], ["coaches"])),
        ),
        (
            "how many members have never logged a single workout at all",
            _activity_registry(),
            _count(("does_activity:any", "exclude", [], ["workouts"])),
        ),
        (
            "members in london",
            _activity_registry(),
            _members(("attr:studio_city", "include", [("w.studio_city", "london")], ["workouts"])),
        ),
        # ONE workout that is both yoga and in london: one join, both filters on its alias
        (
            "members who do yoga in london",
            _activity_registry(),
            _members(("does_activity", "include", [("wa.activity", None), ("wa.studio_city", "london")], ["workouts"])),
        ),
    ],
)
def test_binds_joined_facts(sentence: str, registry: MetricRegistry, expected: tuple) -> None:
    r = _resolves(sentence, registry)
    facts = [
        (
            c.metric.name,
            c.polarity.value,
            [(f.column, f.value) for f in c.metric.filters],
            [j.table for j in c.metric.joins],
        )
        for c in r.conditions
    ]
    assert (r.read, r.group_by, facts) == expected


@pytest.mark.parametrize(
    "sentence,registry,present,absent",
    [
        # numbers render as unquoted literals
        (
            "how many customers aged between 18 and 24",
            _age_registry(),
            ("m_k0.age >= 18", "m_k0.age <= 24"),
            ("'18'", "'24'"),
        ),
        (
            "members since 2020",
            _reg(_space("signup_year"), {"2020": "signup_year"}),
            ("m_k0.signup_year >= 2020",),
            ("'2020'",),
        ),
        (
            "how many members follow a coach at all",
            _coach_registry(),
            ("EXISTS (SELECT 1 FROM coaches",),
            ("coach_name",),
        ),
        ("members who have never logged a workout", _activity_registry(), ("NOT EXISTS", "workouts"), ()),
        ("members who do yoga in london", _activity_registry(), ("EXISTS (SELECT 1 FROM workouts",), ()),
        # grouping by a join dimension must add that join, or GROUP BY names an unjoined alias
        ("per studio_city how many members", _activity_registry(), ("JOIN workouts", "GROUP BY w.studio_city"), ()),
    ],
)
def test_composes_to_sql(sentence: str, registry: MetricRegistry, present: tuple, absent: tuple) -> None:
    sql = _sql(match(sentence, registry))
    assert all(s in sql for s in present), sql
    assert not any(s in sql for s in absent), sql


def test_matcher_output_composes_to_valid_sql() -> None:
    for sentence in (
        "how many soccermoms interested in jazz",
        "soccermoms interested in jazz but not news watchers",
        "soccermoms interested in jazz by region",
    ):
        _sql(_resolves(sentence, _registry()))


def test_age_words_do_not_bind_a_non_age_numeric_dimension() -> None:
    # The bug: "aged 30" became lifetime_spend = 30 because age idioms bound whatever
    # numeric column existed. Ranges now bind only the dimension the sentence names.
    reg = _spend_registry("lifetime_spend")
    for sentence, reason in (
        ("customers aged 30", "unrecognised term '30'"),
        ("customers 30 years old", "unrecognised term '30'"),
        ("customers over 40", "numeric/temporal range not supported here ('over')"),
    ):
        _declines(sentence, reg, reason)
    _declines(
        sentence="customers with lifetime spend over 40", registry=reg, reason="'with' is a word Tier 1 does not read"
    )


# Each answered before the lexicon went back to the base lists: a word none of them names ("about", "with", "up",
# "just", "anything") now declines rather than being skipped.
@pytest.mark.parametrize(
    "sentence,registry",
    [
        ("how many soccermoms are fanatics about jazz", _registry()),
        ("just give me 2020 signups total", _reg(_space("signup_year"), {"2020": "signup_year"})),
        ("members who signed up before 2022", _reg(_space("signup_year"), {"2022": "signup_year"})),
        ("how many policies with a premium over 1000", _policy_registry()),
        ("customers with lifetime spend over 40", _spend_registry("lifetimeSpend")),
        ("members with no workouts in london", _activity_registry()),
        ("members who do yoga in london but have never done anything in nyc", _activity_registry()),
    ],
)
def test_a_word_no_list_names_declines(sentence: str, registry: MetricRegistry) -> None:
    assert isinstance(match(sentence, registry), MatchDecline), sentence


def test_at_least_one_fact_not_mis_bound_as_age() -> None:
    # "at least one hiit workout" quantifies a fact, not an age: never silently age >= 1.
    reg = _reg(_space("age", numeric=("age",), subject=("members",)), {"hiit": "activity"}, _DOES)
    r = match("members with at least one hiit workout", reg)
    if isinstance(r, ResolvedCall):
        assert all(f.value != 1 for c in r.conditions for f in c.metric.filters)
    else:
        assert r.reason == "unsupported term 'least'", r


def test_year_range_binds_signup_year_not_age() -> None:
    # The values resolve to signup_year, so the range binds there, not to the only numeric dimension.
    for sentence in ("members between 2021 and 2023", "members 2021 to 2023", "members 2021-2023"):
        r = _resolves(sentence, _year_age_registry())
        assert _filters(r) == [("m.signup_year", Op.GTE, 2021), ("m.signup_year", Op.LTE, 2023)], sentence


def test_negated_range_is_one_condition_not_two_halves() -> None:
    r = _resolves("members not aged between 18 and 34", _age_registry())
    assert _conds(r) == [_exc("range:m.age")]
    assert _filters(r) == [("m.age", Op.GTE, 18), ("m.age", Op.LTE, 34)]
    assert "NOT EXISTS (SELECT 1 FROM m m_k0 WHERE m_k0.id = m.id AND m_k0.age >= 18 AND m_k0.age <= 34)" in _sql(r)


def test_space_declared_subject_recognized() -> None:
    # The member subject noun comes from the space, not a hardcoded list.
    reg = _reg(MemberSpace(source_table="subscribers", member_key="s.id", subject=("subscribers", "viewers")))
    for sentence in ("how many subscribers do we have", "how many viewers in total"):
        r = _resolves(sentence, reg)
        assert r.read is Read.COUNT and r.conditions == ()


def test_existential_any_concept_is_noop_not_decline() -> None:
    # "any activity" / "every activity" names the concept with no value: skipped, not declined.
    for sentence in ("count elite members in london, any activity", "elite members every activity"):
        assert "attr:plan" in [name for name, _, _ in _conds(_resolves(sentence, _activity_registry()))], sentence


def test_trailing_restatement_noun_absorbed() -> None:
    # The trailing noun restates the bound concept's join table / dimension.
    reg = _activity_registry()
    _resolves("count members who logged a boxing workout", reg)
    assert "attr:studio_city" in [name for name, _, _ in _conds(_resolves("members in london studios", reg))]


def test_aged_lead_in_before_range_regardless_of_pos() -> None:
    # The "aged"/"age" lead-in is transparent even when spaCy tags it ADJ.
    for sentence in ("members aged 20-30", "members age over 40"):
        assert {col for col, _, _ in _filters(_resolves(sentence, _age_registry()))} == {"m.age"}, sentence


def test_unknown_verb_governing_a_value_declines() -> None:
    # "hate" is no declared predicate: binding jazz by class would answer "listens to jazz".
    listens = _fact("listens_to", "plays", "p", "genre", "genre", on="mid")
    reg = _reg(_space(subject=("members",)), {"jazz": "genre"}, listens, triggers=("listen",))
    _declines("members who hate jazz", reg, "unrecognised predicate 'hate' for 'jazz'")
    _resolves("members who listen to jazz", reg)
    _resolves("members listening to jazz", reg)  # inflection via lemma
    _resolves("members who have jazz", reg)  # light verb, no predicate


def test_verb_in_the_metric_name_is_its_declared_predicate() -> None:
    # "bought" is the author's predicate because it is in the metric's own name, matched by lemma.
    reg = _reg(_customer_space(), {"toys": "category"}, _bought())
    _resolves("how many customers bought toys", reg)
    _resolves("how many customers buying toys", reg)
    _declines("how many customers returned toys", reg, "unrecognised predicate 'returned' for 'toys'")


def test_concept_named_before_its_value_is_confirmed_by_the_value() -> None:
    # "a review score of 1": the nouns name the class the value then binds — absorbed.
    scored = _fact(
        "gave_review_score", "reviews", "r", "review_score", "review_score", param="score", on="cid", key="c.id"
    )
    reg = _reg(_customer_space(), {"1": "review_score", "toys": "category"}, scored, _bought())
    r = _resolves("how many customers gave a review score of 1", reg)
    assert [c.metric.name for c in r.conditions] == ["gave_review_score"]
    _declines("how many customers gave a widget score of 1", reg, "unrecognised term 'widget'")
    _declines("how many customers with a review score bought toys", reg, "unrecognised term 'review'")
    _declines("how many customers gave a review score", reg, "unrecognised term 'review'")  # nothing confirms it


def test_comparison_on_a_category_declines() -> None:
    # Ordering applies to numbers (years), not categories.
    reg = _reg(_space("plan", "year"), {"Premium": "plan", "2022": "year"}, synonyms={"premium": "Premium"})
    _declines("members before premium", reg, "numeric/temporal range not supported here ('before')")
    _resolves("members before 2022", reg)


def test_domain_member_nouns_come_from_the_space_not_a_built_in_list() -> None:
    # "customers" is a subject only via the member table's name or a declared subject; "people" always is.
    undeclared = MemberSpace(source_table="accounts", member_key="a.id")
    _resolves("how many customers", _reg(MemberSpace(source_table="customers", member_key="c.id")))
    _resolves("how many people", _reg(undeclared))
    _declines("how many customers", _reg(undeclared), "unrecognised term 'customers'")


@pytest.mark.parametrize(
    "sentence,reason",
    [
        ("soccermoms interested in jazz or rock", "unsupported term 'or'"),
        ("top soccermoms interested in jazz", "unsupported term 'top'"),
        ("how many widgets shipped", "unrecognised term 'widgets'"),
        ("soccermoms interested in jazz and rock", "unrecognised term 'rock'"),
        ("widgets shipped last quarter", "unrecognised term 'widgets'"),
        ("soccermoms interested in jazz in the us", "unrecognised term 'us'"),
        ("soccermoms interested in jazz by region by segment", "more than one group-by is not supported"),
        ("soccermoms interested in jazz by region and segment", "more than one group-by is not supported"),
        ("soccermoms interested in jazz by region segment", "unrecognised term 'segment'"),
        ("soccermoms interested in jazz excluding", "an exclusion ('not' / 'excluding') with nothing to exclude"),
        ("soccermoms interested in jazz last quarter", "unrecognised term 'last'"),
        ("soccermoms interested in polka", "'affinity_to' expects a value that resolves to a known entity"),
        ("", "no known metric in the sentence"),
        ("how many", "no known metric in the sentence"),
        ("soccermoms interested in jazz under 25", "numeric/temporal range not supported here ('under')"),
        ("soccermoms interested in", "'affinity_to' expects a value that resolves to a known entity"),
    ],
)
def test_declines(sentence: str, reason: str) -> None:
    _declines(sentence, _registry(), reason)


@pytest.mark.parametrize(
    "sentence,reason",
    [
        ("members who never bought a widget", "unrecognised term 'widget'"),
        ("members in the us and uk", "multiple values for one member attribute (a set) is not supported"),
        ("elite members activity", "unrecognised term 'activity'"),
    ],
)
def test_declines_with_activity_registry(sentence: str, reason: str) -> None:
    _declines(sentence, _activity_registry(), reason)


@pytest.mark.parametrize(
    "sentence,reason",
    [
        # a bare number never means "the only numeric dimension"; there is no "years old" idiom either
        ("customers under 25", "numeric/temporal range not supported here ('under')"),
        ("customers over 40", "numeric/temporal range not supported here ('over')"),
        ("customers 25 to 34", "unrecognised term '25'"),
        ("members 28 years old", "unrecognised term '28'"),
        ("members 25", "unrecognised term '25'"),
        ("members over twenty", "numeric/temporal range not supported here ('over')"),
    ],
)
def test_declines_with_age_registry(sentence: str, reason: str) -> None:
    _declines(sentence, _age_registry(), reason)


@pytest.mark.parametrize(
    "sentence,registry,reason",
    [
        ("members who follow", _coach_registry(), "'follows_coach' has no value and nothing after it binds that fact"),
        (
            "country breakdown of members who play jazz",
            _classed_registry(),
            "dimension 'country' named without 'by' — say 'by country'",
        ),
        # the value resolves to nothing: never a bogus comparison
        (
            "members who signed up before christmas",
            _reg(_space("signup_year"), {"2022": "signup_year"}),
            "numeric/temporal range not supported here ('before')",
        ),
        # re-routing the artist to fan_of would answer the preset phrase without its preset
        ("fanatics about drake", _fanatics_registry(), "preset 'fanatics about' cannot apply to a artist value"),
        # a trailing noun naming no bound concept is not absorbed as a restatement
        ("elite members last quarter", _reg(_space("plan"), {"elite": "plan"}), "unrecognised term 'last'"),
        # "toys" could be bought OR returned: never pick by registration order
        (
            "how many toys members",
            _reg(
                _space(subject=("members",)),
                {"toys": "category"},
                *(_fact(name, "t", "t", "cat", "category", param="cat", on="mid") for name in ("bought", "returned")),
            ),
            "unrecognised term 'toys'",
        ),
    ],
)
def test_declines_with_own_registry(sentence: str, registry: MetricRegistry, reason: str) -> None:
    _declines(sentence, registry, reason)
