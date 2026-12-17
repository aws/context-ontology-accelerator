# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the minimal deterministic matcher (Part C PoC)."""

from __future__ import annotations

import pytest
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
    Polarity,
    Read,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.values import MappingValueResolver, SetValueResolver

pytestmark = pytest.mark.unit


def _registry() -> MetricRegistry:
    space = MemberSpace(
        source_table="members", member_key="m.id", dimensions={"region": "m.region"}, subject=("customers",)
    )
    soccerfans = FragmentMetric(
        name="soccerfans",
        filters=(Filter(column="m.segment", op=Op.EQ, value="soccerfan"),),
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


def _resolved(sentence: str) -> ResolvedCall:
    r = match(sentence, _registry())
    assert isinstance(r, ResolvedCall), r
    return r


# --- shaping ---------------------------------------------------------------


def test_count_two_conditions() -> None:
    r = _resolved("how many soccerfans interested in jazz")
    assert r.read is Read.COUNT
    names = [c.metric.name for c in r.conditions]
    assert names == ["soccerfans", "affinity_to"]
    assert r.conditions[1].params["topic"] == "jazz"
    assert r.conditions[1].params["threshold"] == "0.5"  # preset default


def test_preset_raises_threshold() -> None:
    r = _resolved("how many soccerfans are fanatics about jazz")
    assert r.conditions[1].params["threshold"] == "0.8"
    assert r.conditions[1].params["topic"] == "jazz"


def test_members_read_when_no_how_many() -> None:
    r = _resolved("soccerfans interested in rock")
    assert r.read is Read.MEMBERS
    assert r.conditions[1].params["topic"] == "rock"


def test_negation_excludes() -> None:
    r = _resolved("soccerfans interested in jazz but not news watchers")
    news = next(c for c in r.conditions if c.metric.name == "news_watchers")
    assert news.polarity is Polarity.EXCLUDE


def test_group_by_implies_count() -> None:
    r = _resolved("soccerfans interested in jazz by region")
    assert r.group_by == "region"
    assert r.read is Read.COUNT  # a bare "by region" means count per region


# --- declines --------------------------------------------------------------


def test_or_declines() -> None:
    assert isinstance(match("soccerfans interested in jazz or rock", _registry()), MatchDecline)


def test_top_declines() -> None:
    assert isinstance(match("top soccerfans interested in jazz", _registry()), MatchDecline)


def test_no_known_metric_declines() -> None:
    assert isinstance(match("how many widgets shipped", _registry()), MatchDecline)


# --- robustness across phrasings -------------------------------------------


def test_trailing_punctuation_stripped() -> None:
    r = _resolved("How many soccerfans interested in jazz?")
    assert r.read is Read.COUNT
    assert r.conditions[1].params["topic"] == "jazz"  # not "jazz?"


def test_count_verb_sets_count() -> None:
    assert _resolved("count soccerfans interested in jazz").read is Read.COUNT


def test_singular_matches_plural_name() -> None:
    r = _resolved("a soccerfan interested in jazz")
    assert [c.metric.name for c in r.conditions] == ["soccerfans", "affinity_to"]


def test_filler_words_ignored() -> None:
    r = _resolved("show me the soccerfans who are interested in jazz")
    assert [c.metric.name for c in r.conditions] == ["soccerfans", "affinity_to"]


def test_multi_word_value() -> None:
    r = _resolved("soccerfans interested in classical music")
    assert r.conditions[1].params["topic"] == "classical music"


@pytest.mark.parametrize("subject", ["members", "people", "customers"])
def test_member_noun_subject_is_filler(subject: str) -> None:
    # "members/people/customers interested in jazz" names the member rows (default read).
    r = _resolved(f"{subject} interested in jazz")
    assert [c.metric.name for c in r.conditions] == ["affinity_to"]
    assert r.read is Read.MEMBERS


@pytest.mark.parametrize("word", ["excluding", "without", "except"])
def test_exclusion_synonyms(word: str) -> None:
    r = _resolved(f"soccerfans interested in jazz {word} news watchers")
    news = next(c for c in r.conditions if c.metric.name == "news_watchers")
    assert news.polarity is Polarity.EXCLUDE


def test_unrecognised_term_declines_not_drops() -> None:
    # "and rock" is an elided predicate we don't support — decline, don't silently
    # drop "rock" and answer a narrower question than was asked.
    assert isinstance(match("soccerfans interested in jazz and rock", _registry()), MatchDecline)


def test_unknown_metric_declines() -> None:
    assert isinstance(match("widgets shipped last quarter", _registry()), MatchDecline)


def test_trailing_clause_preposition_declines_not_corrupts_value() -> None:
    # "...jazz in the US" is an unsupported attribute filter — it must decline, not
    # swallow "in" into the topic (which would compose a query for a bogus value).
    r = match("soccerfans interested in jazz in the us", _registry())
    assert isinstance(r, MatchDecline)


def test_second_group_by_declines_not_overwrites() -> None:
    # A second "by" must decline rather than silently drop the first dimension.
    r = match("soccerfans interested in jazz by region by segment", _registry())
    assert isinstance(r, MatchDecline)


@pytest.mark.parametrize(
    "sentence",
    [
        "soccerfans interested in jazz by region and segment",  # conjoined
        "soccerfans interested in jazz by region segment",  # adjacent
    ],
)
def test_conjoined_second_group_by_declines(sentence: str) -> None:
    # A multi-dimension group-by ("by region and segment") must decline, not silently
    # resolve with only the first dimension.
    assert isinstance(match(sentence, _registry()), MatchDecline)


def test_trailing_exclusion_with_nothing_declines() -> None:
    # "excluding" with no metric after it must decline, not be silently ignored.
    assert isinstance(match("soccerfans interested in jazz excluding", _registry()), MatchDecline)


def test_trailing_qualifier_not_folded_into_value() -> None:
    # "jazz last quarter": the A-Box resolver knows "jazz" but not "jazz last quarter",
    # so "jazz" resolves and "last" is leftover → decline, not topic='jazz last quarter'.
    assert isinstance(match("soccerfans interested in jazz last quarter", _registry()), MatchDecline)


def test_unknown_value_declines() -> None:
    # A value the A-Box doesn't know declines rather than resolving a bogus topic.
    assert isinstance(match("soccerfans interested in polka", _registry()), MatchDecline)


def test_all_members_count_no_conditions() -> None:
    # "how many customers" names the subject with no filter → count of all members.
    r = _resolved("how many customers do we have in total")
    assert r.read is Read.COUNT
    assert r.conditions == ()


def test_bare_subject_lists_all_members() -> None:
    r = _resolved("show me all customers")
    assert r.read is Read.MEMBERS
    assert r.conditions == ()


def test_empty_and_garbage_still_decline() -> None:
    assert isinstance(match("", _registry()), MatchDecline)
    assert isinstance(match("how many", _registry()), MatchDecline)  # no subject, no metric


def _age_registry() -> MetricRegistry:
    space = MemberSpace(
        source_table="m", member_key="m.id", dimensions={"age": "m.age"}, numeric=("age",), subject=("customers",)
    )
    return MetricRegistry(space, SetValueResolver(set()))


@pytest.mark.parametrize(
    "sentence,expected_ops",
    [
        ("how many customers aged under 25", [(Op.LT, 25)]),
        ("customers age over 40", [(Op.GT, 40)]),
        ("customers aged more than 2", [(Op.GT, 2)]),
        ("customers aged at least 18", [(Op.GTE, 18)]),
        ("customers aged between 18 and 24", [(Op.GTE, 18), (Op.LTE, 24)]),
        ("customers aged 25 to 34", [(Op.GTE, 25), (Op.LTE, 34)]),
    ],
)
def test_numeric_ranges_bind_to_numeric_dimension(sentence: str, expected_ops: list) -> None:
    r = match(sentence, _age_registry())
    assert isinstance(r, ResolvedCall), r
    filters = [(f.op, f.value) for c in r.conditions for f in c.metric.filters]
    assert filters == expected_ops  # values are real ints, not strings


def test_range_composes_to_unquoted_sql() -> None:
    # The number must render as an unquoted SQL literal (age >= 25), not '25'.
    from coa_serve.tier1.composer.sql.composer import ComposeOk, compose

    r = compose(match("how many customers aged between 18 and 24", _age_registry()))
    assert isinstance(r, ComposeOk)
    assert "m_k0.age >= 18" in r.sql and "m_k0.age <= 24" in r.sql
    assert "'18'" not in r.sql and "'24'" not in r.sql


def test_temporal_comparison_binds_year_dimension() -> None:
    # "signed up before 2022": 2022 resolves to signup_year, "before" supplies <, so this
    # binds signup_year < 2022 (not an equality, and not a silent drop of "before").
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"signup_year": "m.signup_year"})
    reg = MetricRegistry(space, MappingValueResolver({"2022": "signup_year"}))
    r = match("members who signed up before 2022", reg)
    assert isinstance(r, ResolvedCall)
    assert [(f.op, f.value) for c in r.conditions for f in c.metric.filters] == [(Op.LT, 2022)]


def test_temporal_comparison_composes_unquoted() -> None:
    import sqlglot

    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"signup_year": "m.signup_year"})
    reg = MetricRegistry(space, MappingValueResolver({"2020": "signup_year"}))
    r = compose(match("members since 2020", reg))
    assert isinstance(r, ComposeOk)
    assert "m_k0.signup_year >= 2020" in r.sql and "'2020'" not in r.sql
    assert len(sqlglot.parse(r.sql, read="trino")) == 1


def test_comparison_value_not_a_dimension_declines() -> None:
    # "before christmas" — the value resolves to nothing, so it declines, never silently
    # binds a bogus comparison.
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"signup_year": "m.signup_year"})
    reg = MetricRegistry(space, MappingValueResolver({"2022": "signup_year"}))
    assert isinstance(match("members who signed up before christmas", reg), MatchDecline)


def _coach_registry() -> MetricRegistry:
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"country": "m.country"}, subject=("members",))
    follows = FragmentMetric(
        name="follows_coach",
        joins=(Join("coaches", "c", (JoinOn("c.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("c.coach_name", Op.EQ, param="coach"),),
        parameters={"coach": MetricParameter("coach", ParamType.ENTITY, entity_class="coach")},
    )
    values = MappingValueResolver({"alex": "coach", "us": "country"})
    return MetricRegistry(space, values).add(follows, triggers=("follow", "follows", "following"))


def test_unparameterized_existence_binds_any() -> None:
    # "follow a coach at all" — no coach named, but "coach" restates the metric's fact, so
    # this is "has ANY coach": keep the join, drop the value filter.
    r = match("how many members follow a coach at all", _coach_registry())
    assert isinstance(r, ResolvedCall) and r.read is Read.COUNT
    cond = next(c for c in r.conditions if c.metric.name == "follows_coach:any")
    assert cond.metric.joins and cond.metric.filters == ()


def test_existence_composes_to_join_without_value_filter() -> None:
    import sqlglot

    r = compose(match("how many members follow a coach at all", _coach_registry()))
    assert isinstance(r, ComposeOk)
    assert "EXISTS (SELECT 1 FROM coaches" in r.sql and "coach_name" not in r.sql
    assert len(sqlglot.parse(r.sql, read="trino")) == 1


def test_trigger_with_genuinely_missing_value_still_declines() -> None:
    # "follow" with nothing after it (no coach, no fact restatement) must still decline.
    assert isinstance(match("members who follow", _coach_registry()), MatchDecline)


def test_negated_bare_existence_binds_not_any() -> None:
    # "never logged a single workout at all" — negation over a bare fact noun (no value,
    # no trigger). "a single" is existential emphasis; "workout" names the workouts fact.
    # Resolves to EXCLUDE does_activity:any → NOT EXISTS any workout.
    r = match("how many members have never logged a single workout at all", _activity_registry())
    assert isinstance(r, ResolvedCall) and r.read is Read.COUNT
    cond = next(c for c in r.conditions if c.metric.name == "does_activity:any")
    assert cond.polarity is Polarity.EXCLUDE and cond.metric.joins and cond.metric.filters == ()


def test_negated_bare_existence_composes_to_not_exists() -> None:
    import sqlglot

    r = compose(match("members who have never logged a workout", _activity_registry()))
    assert isinstance(r, ComposeOk)
    assert "NOT EXISTS" in r.sql and "workouts" in r.sql
    assert len(sqlglot.parse(r.sql, read="trino")) == 1


def test_negation_over_unknown_noun_still_declines() -> None:
    # "never bought a widget" — "widget" names no fact in the schema, so negated existence
    # finds nothing to bind and it declines (no silent no-op).
    assert isinstance(match("members who never bought a widget", _activity_registry()), MatchDecline)


def test_exact_numeric_equality_binds() -> None:
    # "age 25 exactly" is a filter age = 25 (not a group-by, not a range start).
    r = match("members age 25 exactly", _age_registry())
    assert isinstance(r, ResolvedCall)
    assert [(f.op, f.value) for c in r.conditions for f in c.metric.filters] == [(Op.EQ, 25)]


def test_age_lead_in_lone_number_is_exact_equality() -> None:
    # "members age 35 in australia" — an explicit "age" lead-in with a lone number (no
    # following range token) is an exact age filter, not a decline.
    r = match("members age 35", _age_registry())
    assert isinstance(r, ResolvedCall)
    assert [(f.op, f.value) for c in r.conditions for f in c.metric.filters] == [(Op.EQ, 35)]


@pytest.mark.parametrize(
    "sentence", ["customers under 25", "customers over 40", "customers 25 to 34", "members 28 years old"]
)
def test_range_without_a_named_dimension_declines(sentence: str) -> None:
    # A bare number says nothing about which column it is about — never "the only numeric
    # dimension". (There is no built-in "years old" idiom either: that assumed age.)
    assert isinstance(match(sentence, _age_registry()), MatchDecline)


def test_age_words_do_not_bind_a_non_age_numeric_dimension() -> None:
    # The bug: "aged 30" became lifetime_spend = 30 because age idioms bound whatever
    # numeric column existed. Ranges now bind only the dimension the sentence names.
    space = MemberSpace(
        source_table="c",
        member_key="c.id",
        dimensions={"lifetime_spend": "c.lifetime_spend"},
        subject=("customers",),
        numeric=("lifetime_spend",),
    )
    reg = MetricRegistry(space, SetValueResolver(set()))
    for sentence in ("customers aged 30", "customers 30 years old", "customers over 40"):
        assert isinstance(match(sentence, reg), MatchDecline), sentence
    r = match("customers with lifetime spend over 40", reg)
    assert isinstance(r, ResolvedCall), r
    assert [(f.column, f.op, f.value) for c in r.conditions for f in c.metric.filters] == [
        ("c.lifetime_spend", Op.GT, 40)
    ]


def test_presentation_verb_prefix_is_scaffolding() -> None:
    # A sentence-initial "Show" (which the small spaCy model mis-tags as non-VERB) is a
    # presentation word, not a value — it must not block the rest of the query.
    r = match("show elite members", _activity_registry())
    assert isinstance(r, ResolvedCall)
    assert any(c.metric.name == "attr:plan" for c in r.conditions)


def test_negated_qualified_existence_colocates_not_drops() -> None:
    # "no workouts in london" = NOT EXISTS a workout whose studio_city is london. The "in
    # london" qualifier must co-locate into the negated existence, never be dropped.
    r = match("members with no workouts in london", _activity_registry())
    assert isinstance(r, ResolvedCall)
    cond = next(c for c in r.conditions if c.polarity is Polarity.EXCLUDE)
    assert cond.metric.joins and any(f.value == "london" for f in cond.metric.filters)


def test_bare_stray_number_without_age_lead_in_declines() -> None:
    # Without the explicit "age"/"aged" lead-in, a lone number is NOT guessed as an age —
    # "members 25" declines rather than inventing age = 25.
    assert isinstance(match("members 25", _age_registry()), MatchDecline)


def test_at_least_one_fact_not_mis_bound_as_age() -> None:
    # "at least one hiit workout" quantifies a fact (>=1 workout), not an age. With a
    # numeric age dimension present it must NOT silently bind age >= 1.
    space = MemberSpace(
        source_table="m", member_key="m.id", dimensions={"age": "m.age"}, numeric=("age",), subject=("members",)
    )
    does = FragmentMetric(
        name="does_activity",
        joins=(Join("workouts", "wa", (JoinOn("wa.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("wa.activity", Op.EQ, param="activity"),),
        parameters={"activity": MetricParameter("activity", ParamType.ENTITY, entity_class="activity")},
    )
    reg = MetricRegistry(space, MappingValueResolver({"hiit": "activity"})).add(does)
    r = match("members with at least one hiit workout", reg)
    # Either way it must not contain an age filter of 1 (the silent corruption).
    if isinstance(r, ResolvedCall):
        assert all(f.value != 1 for c in r.conditions for f in c.metric.filters)
    else:
        assert isinstance(r, MatchDecline)


def _year_age_registry() -> MetricRegistry:
    space = MemberSpace(
        source_table="m",
        member_key="m.id",
        dimensions={"age": "m.age", "signup_year": "m.signup_year"},
        numeric=("age",),
        subject=("members",),
    )
    vals = MappingValueResolver({y: "signup_year" for y in ("2020", "2021", "2022", "2023")})
    return MetricRegistry(space, vals)


def test_year_range_binds_signup_year_not_age() -> None:
    # "between 2021 and 2023" — the values resolve to signup_year, so the range binds there,
    # NOT to the age column just because age is the only numeric dimension.
    for sentence in ("members between 2021 and 2023", "members 2021 to 2023", "members 2021-2023"):
        r = match(sentence, _year_age_registry())
        assert isinstance(r, ResolvedCall), sentence
        cols = {f.column for c in r.conditions for f in c.metric.filters}
        assert cols == {"m.signup_year"}, sentence


def test_named_age_range_binds_age() -> None:
    r = match("members aged between 18 and 34", _year_age_registry())
    assert isinstance(r, ResolvedCall)
    assert {f.column for c in r.conditions for f in c.metric.filters} == {"m.age"}


def test_negated_range_is_one_condition_not_two_halves() -> None:
    # "not between 18 and 34" must render NOT (age>=18 AND age<=34), i.e. ONE excluded
    # condition carrying both bounds — not two independent NOT halves.
    r = match("members not aged between 18 and 34", _age_registry())
    assert isinstance(r, ResolvedCall)
    excl = [c for c in r.conditions if c.polarity is Polarity.EXCLUDE]
    assert len(excl) == 1 and len(excl[0].metric.filters) == 2
    out = compose(r)
    assert isinstance(out, ComposeOk)
    assert "NOT EXISTS (SELECT 1 FROM m m_k0 WHERE m_k0.id = m.id AND m_k0.age >= 18 AND m_k0.age <= 34)" in out.sql


def test_spelled_out_number_declines_not_quoted() -> None:
    # "over twenty" must decline — never render age > 'twenty' (a lexical compare).
    r = match("members over twenty", _age_registry())
    assert isinstance(r, MatchDecline)


def test_range_without_numeric_dimension_declines() -> None:
    # No numeric dimension declared → "under 25" has nowhere to bind → decline.
    assert isinstance(match("soccerfans interested in jazz under 25", _registry()), MatchDecline)


def _classed_registry() -> MetricRegistry:
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"country": "m.country"})
    listens = FragmentMetric(
        name="listens_to",
        joins=(Join("plays", "p", (JoinOn("p.mid", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("p.genre", Op.EQ, param="genre"),),
        parameters={"genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre")},
        presets={"play": {}},
    )
    fan = FragmentMetric(
        name="fan_of",
        joins=(Join("plays", "pa", (JoinOn("pa.mid", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("pa.artist", Op.EQ, param="artist"),),
        parameters={"artist": MetricParameter("artist", ParamType.ENTITY, entity_class="artist")},
        presets={"fan of": {}},
    )
    values = MappingValueResolver({"jazz": "genre", "drake": "artist", "us": "country"})
    return MetricRegistry(space, values).add(listens).add(fan)


def test_preset_trigger_wrong_class_declines_not_drops_preset() -> None:
    # "fanatics about <artist>" triggers a genre preset, but the value is an artist →
    # re-routing would drop the preset bindings, so it declines rather than answer a
    # preset phrase without its preset.
    space = MemberSpace(source_table="m", member_key="m.id")
    genre_m = FragmentMetric(
        name="listens_to",
        joins=(Join("plays", "p", (JoinOn("p.mid", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("p.genre", Op.EQ, param="genre"), Filter("p.score", Op.GT, param="threshold")),
        parameters={
            "genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre"),
            "threshold": MetricParameter("threshold", ParamType.NUMBER, default="0.5"),
        },
        presets={"fanatics about": {"threshold": "0.9"}},
    )
    fan = FragmentMetric(
        name="fan_of",
        joins=(Join("plays", "pa", (JoinOn("pa.mid", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("pa.artist", Op.EQ, param="artist"),),
        parameters={"artist": MetricParameter("artist", ParamType.ENTITY, entity_class="artist")},
    )
    reg = MetricRegistry(space, MappingValueResolver({"drake": "artist"})).add(genre_m).add(fan)
    assert isinstance(match("fanatics about drake", reg), MatchDecline)


def test_trigger_value_wrong_class_reroutes_not_corrupts() -> None:
    # "play drake" triggers listens_to (genre), but "drake" is an artist → must re-route
    # to fan_of, not write p.genre='drake'.
    r = match("how many play drake", _classed_registry())
    assert isinstance(r, ResolvedCall)
    assert [c.metric.name for c in r.conditions] == ["fan_of"]
    assert r.conditions[0].params == {"artist": "drake"}


def test_count_at_end_sets_count() -> None:
    r = match("members who play jazz - how many", _classed_registry())
    assert isinstance(r, ResolvedCall) and r.read is Read.COUNT


def test_bare_dimension_without_by_declines() -> None:
    # "country breakdown" (grouping dim stated without "by") must decline, not drop it.
    assert isinstance(match("country breakdown of members who play jazz", _classed_registry()), MatchDecline)


def test_hyphen_compound_value_binds() -> None:
    # "free-plan" is one token the A-Box doesn't know; the part before the hyphen
    # ("free") is a known plan value → bind it, consuming the whole token.
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"plan": "m.plan"})
    reg = MetricRegistry(space, MappingValueResolver({"free": "plan"}))
    r = match("how many free-plan members", reg)
    assert isinstance(r, ResolvedCall)
    assert r.conditions[0].metric.filters[0].value == "free"


def test_multi_word_dimension_name_group_by() -> None:
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"signup_year": "m.signup_year"})
    reg = MetricRegistry(space, SetValueResolver(set()))
    r = match("breakdown of members by signup year", reg)
    assert isinstance(r, ResolvedCall)
    assert r.group_by == "signup_year" and r.read is Read.COUNT


def test_attribute_then_dimension_name_is_restatement() -> None:
    # "us country" — "us" binds country, trailing "country" restates it → not a decline.
    r = match("how many members in us country who play jazz", _classed_registry())
    assert isinstance(r, ResolvedCall)
    assert any(c.metric.name == "attr:country" for c in r.conditions)


def test_space_declared_subject_recognized() -> None:
    # The member subject noun comes from the space, not a hardcoded list — a streaming
    # customer whose members are "subscribers" is recognized without any code change.
    space = MemberSpace(source_table="subscribers", member_key="s.id", subject=("subscribers", "viewers"))
    reg = MetricRegistry(space, SetValueResolver(set()))
    for sentence in ("how many subscribers do we have", "how many viewers in total"):
        r = match(sentence, reg)
        assert isinstance(r, ResolvedCall) and r.read is Read.COUNT and r.conditions == ()


def test_metric_without_value_declines() -> None:
    assert isinstance(match("soccerfans interested in", _registry()), MatchDecline)


# --- regressions locked in from the PulseFit blind set ---------------------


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
    does = FragmentMetric(
        name="does_activity",
        joins=(Join("workouts", "wa", (JoinOn("wa.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("wa.activity", Op.EQ, param="activity"),),
        parameters={"activity": MetricParameter("activity", ParamType.ENTITY, entity_class="activity")},
    )
    values = MappingValueResolver(
        {
            "yoga": "activity",
            "boxing": "activity",
            "london": "studio_city",
            "nyc": "studio_city",
            "us": "country",
            "elite": "plan",
            "plus": "plan",
        }
    )
    return MetricRegistry(space, values).add(does, triggers=("do", "does", "logs"))


def test_auxiliary_do_does_not_fire_metric_trigger() -> None:
    # "do we have" — "do" is an auxiliary (spaCy AUX), not the activity trigger; it must
    # not fire does_activity and then demand a value. The member attributes still bind.
    r = match("how many elite members do we have in the us", _activity_registry())
    assert isinstance(r, ResolvedCall) and r.read is Read.COUNT
    assert [c.metric.name for c in r.conditions] == ["attr:plan", "attr:country"]


def test_verb_do_still_fires_metric_trigger() -> None:
    # "do yoga" — here "do" is a VERB; the trigger fires and binds the activity.
    r = match("members who do yoga", _activity_registry())
    assert isinstance(r, ResolvedCall)
    assert r.conditions[0].metric.name == "does_activity"
    assert r.conditions[0].params == {"activity": "yoga"}


def test_a_word_the_model_tags_as_grammar_is_no_value_even_when_one_is_stored() -> None:
    # "plus" is tagged CCONJ and "us" PRON by spaCy: whatever the A-Box stores, such a word alone is the question's
    # grammar ("love us"), so the sentence declines rather than answer with a value no word of it names. The same
    # words written as names (tagged PROPN) still bind.
    assert isinstance(match("us members on plus plan", _activity_registry()), MatchDecline)
    r = match("members in the US", _activity_registry())
    assert isinstance(r, ResolvedCall)
    assert {c.metric.name for c in r.conditions} == {"attr:country"}


def test_same_member_attribute_set_declines_not_corrupts() -> None:
    # "US and UK" is two m.country equalities that AND to zero rows — decline the value
    # set rather than compose an unsatisfiable query.
    assert isinstance(match("members in the us and uk", _activity_registry()), MatchDecline)


def test_two_join_facts_do_not_conflict() -> None:
    # Two activities ("yoga and boxing") are satisfiable (separate workout rows) — they
    # carry a join and must NOT trip the same-attribute conflict guard.
    r = match("members who do yoga and boxing", _activity_registry())
    assert isinstance(r, ResolvedCall)
    assert [c.metric.name for c in r.conditions] == ["does_activity", "does_activity"]


def test_join_dimension_binds_through_its_join() -> None:
    # Standalone "in london" (no activity to co-locate with) is a studio_city filter
    # reached via the workouts join — a condition carrying that join.
    r = match("members in london", _activity_registry())
    assert isinstance(r, ResolvedCall)
    city = next(c for c in r.conditions if c.metric.name == "attr:studio_city")
    assert city.metric.joins and city.metric.joins[0].table == "workouts"
    assert city.metric.filters[0].value == "london"


def test_activity_and_city_colocate_on_one_join() -> None:
    # "yoga in london" is ONE workout that is both yoga and in london — a single join with
    # both filters, not two decoupled joins (which would match yoga-anywhere AND any-london
    # workout, silently broadening the result).
    r = match("members who do yoga in london", _activity_registry())
    assert isinstance(r, ResolvedCall)
    assert len(r.conditions) == 1
    cols = {f.column for f in r.conditions[0].metric.filters}
    assert cols == {"wa.activity", "wa.studio_city"}  # same alias, one row
    assert len(r.conditions[0].metric.joins) == 1


def test_colocated_positive_then_negated_city_stays_separate() -> None:
    # "yoga in london but never anything in nyc": yoga+london co-locate (INCLUDE), the nyc
    # exclusion is a separate NOT-EXISTS, not merged into the positive row.
    r = match("members who do yoga in london but have never done anything in nyc", _activity_registry())
    assert isinstance(r, ResolvedCall)
    pos = r.conditions[0]
    assert {f.column for f in pos.metric.filters} == {"wa.activity", "wa.studio_city"}
    assert any(c.polarity is Polarity.EXCLUDE for c in r.conditions)


def test_join_dimension_composes_to_valid_sql() -> None:
    import sqlglot

    r = compose(match("members who do yoga in london", _activity_registry()))
    assert isinstance(r, ComposeOk)
    assert "EXISTS (SELECT 1 FROM workouts" in r.sql
    assert len(sqlglot.parse(r.sql, read="trino")) == 1


def test_per_dimension_is_group_by() -> None:
    # "per country" groups exactly like "by country".
    r = match("count elite members per country", _activity_registry())
    assert isinstance(r, ResolvedCall)
    assert r.group_by == "country" and r.read is Read.COUNT


def test_group_by_join_dimension_brings_its_join() -> None:
    # "per studio_city" groups by a column on the workouts join — the composer must add
    # that join, or the GROUP BY references an unjoined alias (valid-parsing, wrong SQL).
    import sqlglot

    r = compose(match("per studio_city how many members", _activity_registry()))
    assert isinstance(r, ComposeOk)
    assert "JOIN workouts" in r.sql and "GROUP BY w.studio_city" in r.sql
    assert len(sqlglot.parse(r.sql, read="trino")) == 1


def test_existential_any_concept_is_noop_not_decline() -> None:
    # "any activity" / "every activity" names the concept with no value — it is not a
    # filter, so it is skipped (no-op), not declined. elite + nyc still resolve.
    reg = _activity_registry()
    for sentence in ("count elite members in london, any activity", "elite members every activity"):
        r = match(sentence, reg)
        assert isinstance(r, ResolvedCall), sentence
        assert any(c.metric.name == "attr:plan" for c in r.conditions)


def test_bare_concept_noun_without_quantifier_still_declines() -> None:
    # Without the existential quantifier, a bare concept noun ("activity") stated with no
    # value is NOT a no-op — it must still decline, not be silently absorbed.
    assert isinstance(match("elite members activity", _activity_registry()), MatchDecline)


def test_agentive_noun_synonym_binds_activity() -> None:
    # "cyclists" is an altLabel of the cycling activity; it binds the activity metric.
    space = MemberSpace(source_table="m", member_key="m.id", subject=("members",))
    does = FragmentMetric(
        name="does_activity",
        joins=(Join("workouts", "wa", (JoinOn("wa.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("wa.activity", Op.EQ, param="activity"),),
        parameters={"activity": MetricParameter("activity", ParamType.ENTITY, entity_class="activity")},
    )
    reg = MetricRegistry(space, MappingValueResolver({"cycling": "activity"}, {"cyclists": "cycling"})).add(does)
    r = match("how many cyclists", reg)
    assert isinstance(r, ResolvedCall)
    assert r.conditions[0].params == {"activity": "cycling"}


def test_ppl_is_a_member_subject() -> None:
    # "ppl" is universal slang for people — a member subject, so "pilates ppl" is the
    # activity plus a subject noun, not an unrecognised term.
    space = MemberSpace(source_table="m", member_key="m.id", subject=("members",))
    does = FragmentMetric(
        name="does_activity",
        joins=(Join("workouts", "wa", (JoinOn("wa.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("wa.activity", Op.EQ, param="activity"),),
        parameters={"activity": MetricParameter("activity", ParamType.ENTITY, entity_class="activity")},
    )
    reg = MetricRegistry(space, MappingValueResolver({"pilates": "activity"})).add(does)
    r = match("pilates ppl", reg)
    assert isinstance(r, ResolvedCall)
    assert r.conditions[0].params == {"activity": "pilates"}


def test_trailing_total_is_count_not_dropped() -> None:
    # "2020 signups total" — "total" is a count signal (spaCy mis-tags it VERB); it must
    # set COUNT, not be silently skipped leaving a members read.
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"signup_year": "m.signup_year"})
    reg = MetricRegistry(space, MappingValueResolver({"2020": "signup_year"}))
    r = match("just give me 2020 signups total", reg)
    assert isinstance(r, ResolvedCall) and r.read is Read.COUNT


def test_synonym_resolves_to_canonical_value() -> None:
    # A demonym ("french") is an A-Box altLabel of the country; it must bind the
    # canonical value ("france"), not the surface form.
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"country": "m.country"})
    reg = MetricRegistry(space, MappingValueResolver({"france": "country"}, {"french": "france"}))
    r = match("how many french members", reg)
    assert isinstance(r, ResolvedCall)
    assert r.conditions[0].metric.filters[0].value == "france"


def test_multiword_synonym_consumes_whole_surface() -> None:
    # "strength training" is an altLabel of the activity "strength" — the trailing
    # "training" is consumed as part of the surface form, not left to decline.
    r = match("members who do strength training", _training_registry())
    assert isinstance(r, ResolvedCall)
    assert r.conditions[0].params == {"activity": "strength"}


def test_trailing_restatement_noun_absorbed() -> None:
    # "boxing workout" / "toronto studios": the trailing noun restates the bound
    # concept's join table / dimension, so it is absorbed, not declined.
    reg = _activity_registry()
    assert isinstance(match("count members who logged a boxing workout", reg), ResolvedCall)
    r = match("members in london studios", reg)
    assert isinstance(r, ResolvedCall)
    assert any(c.metric.name == "attr:studio_city" for c in r.conditions)


def test_trailing_non_restatement_noun_still_declines() -> None:
    # A trailing noun that does NOT name the bound concept ("jazz last quarter"-style)
    # must still decline — restatement absorption must not become a silent drop.
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"plan": "m.plan"})
    reg = MetricRegistry(space, MappingValueResolver({"elite": "plan"}))
    assert isinstance(match("elite members last quarter", reg), MatchDecline)


def test_aged_lead_in_before_range_regardless_of_pos() -> None:
    # "aged 20-30" and "age over 40" — the "aged"/"age" lead-in is transparent even
    # when spaCy tags it ADJ (not VERB), so the range still binds.
    for sentence in ("members aged 20-30", "members age over 40"):
        r = match(sentence, _age_registry())
        assert isinstance(r, ResolvedCall), sentence
        assert all(f.column == "m.age" for c in r.conditions for f in c.metric.filters)


def _training_registry() -> MetricRegistry:
    space = MemberSpace(source_table="members", member_key="m.id", subject=("members",))
    does = FragmentMetric(
        name="does_activity",
        joins=(Join("workouts", "wa", (JoinOn("wa.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("wa.activity", Op.EQ, param="activity"),),
        parameters={"activity": MetricParameter("activity", ParamType.ENTITY, entity_class="activity")},
    )
    values = MappingValueResolver({"strength": "activity"}, {"strength training": "strength"})
    return MetricRegistry(space, values).add(does, triggers=("do", "does"))


# --- end to end (matcher → composer) ---------------------------------------


def test_matcher_output_composes_to_valid_sql() -> None:
    import sqlglot

    for sentence in (
        "how many soccerfans interested in jazz",
        "soccerfans interested in jazz but not news watchers",
        "soccerfans interested in jazz by region",
    ):
        r = compose(_resolved(sentence))
        assert isinstance(r, ComposeOk)
        assert len(sqlglot.parse(r.sql, read="trino")) == 1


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
    values = MappingValueResolver({"beverages": "category", "seafood": "category", "usa": "country"})
    # The author declares the predicate ("order"); inflections match through the lemma.
    return MetricRegistry(space, values).add(ordered, triggers=("order",))


def test_negated_verb_spelling_a_fact_table_excludes_the_value() -> None:
    # "did not ORDER seafood": "order" is the verb, not a negated fact noun — the exclusion
    # applies to seafood, never "has no orders at all" + seafood included.
    r = match("how many customers in the usa did not order seafood", _category_registry())
    assert isinstance(r, ResolvedCall)
    excluded = [c for c in r.conditions if c.polarity is Polarity.EXCLUDE]
    assert len(excluded) == 1 and excluded[0].params == {"category": "seafood"}


def test_two_values_of_a_multi_join_metric_stay_separate() -> None:
    r = match("how many customers ordered beverages and seafood", _category_registry())
    assert isinstance(r, ResolvedCall)
    assert [c.params for c in r.conditions] == [{"category": "beverages"}, {"category": "seafood"}]


def test_named_numeric_dimension_is_range_lead_in() -> None:
    # "premium over 1000": a declared numeric dimension named before its range is a lead-in
    # that also picks the column — not "dimension named without 'by'".
    space = MemberSpace(
        source_table="policy",
        member_key="pol.id",
        dimensions={"premium": "pol.premium", "age": "pol.age"},
        numeric=("premium", "age"),
        subject=("policies",),
    )
    r = match("how many policies with a premium over 1000", MetricRegistry(space, MappingValueResolver({})))
    assert isinstance(r, ResolvedCall)
    assert [(f.column, f.op, f.value) for c in r.conditions for f in c.metric.filters] == [("pol.premium", Op.GT, 1000)]


def _filler_registry() -> MetricRegistry:
    space = MemberSpace(
        source_table="m",
        member_key="m.id",
        dimensions={"grade": "m.grade", "region": "m.region", "plan": "m.plan", "country": "m.country"},
        subject=("members",),
    )
    values = MappingValueResolver(
        {"A": "grade", "All": "region", "Premium": "plan", "plus": "plan", "us": "country"},
        {"a": "A", "all": "All", "premium": "Premium"},
    )
    return MetricRegistry(space, values)


@pytest.mark.parametrize(
    "sentence,expected",
    [
        ("members have a premium plan", [("m.plan", "Premium")]),  # "a" is not grade='A'
        ("show all members", []),  # "all" is not region='All'
    ],
)
def test_articles_and_quantifiers_never_bind_as_values(sentence: str, expected: list) -> None:
    r = match(sentence, _filler_registry())
    assert isinstance(r, ResolvedCall), r
    assert [(f.column, f.value) for c in r.conditions for f in c.metric.filters] == expected


def test_unknown_verb_governing_a_value_declines() -> None:
    # "hate" is no declared predicate: binding jazz by class would answer "listens to jazz".
    space = MemberSpace(source_table="m", member_key="m.id", subject=("members",))
    listens = FragmentMetric(
        name="listens_to",
        joins=(Join("plays", "p", (JoinOn("p.mid", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("p.genre", Op.EQ, param="genre"),),
        parameters={"genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre")},
    )
    reg = MetricRegistry(space, MappingValueResolver({"jazz": "genre"})).add(listens, triggers=("listen",))
    assert isinstance(match("members who hate jazz", reg), MatchDecline)
    assert isinstance(match("members who listen to jazz", reg), ResolvedCall)
    assert isinstance(match("members listening to jazz", reg), ResolvedCall)  # inflection via lemma
    assert isinstance(match("members who have jazz", reg), ResolvedCall)  # light verb, no predicate


def test_verb_in_the_metric_name_is_its_declared_predicate() -> None:
    # No synonyms declared: "bought" is still the author's predicate because it is in the
    # metric's own name (bought_category), matched by lemma ("buy"). Any other verb isn't.
    space = MemberSpace(source_table="c", member_key="c.id", subject=("customers",))
    bought = FragmentMetric(
        name="bought_category",
        joins=(Join("items", "i", (JoinOn("i.cid", "c.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("i.category", Op.EQ, param="category"),),
        parameters={"category": MetricParameter("category", ParamType.ENTITY, entity_class="category")},
    )
    reg = MetricRegistry(space, MappingValueResolver({"toys": "category"})).add(bought)
    assert isinstance(match("how many customers bought toys", reg), ResolvedCall)
    assert isinstance(match("how many customers buying toys", reg), ResolvedCall)
    assert isinstance(match("how many customers returned toys", reg), MatchDecline)


def test_concept_named_before_its_value_is_confirmed_by_the_value() -> None:
    # "a review score of 1": the nouns name the class the value then binds — absorbed.
    # A noun naming a different concept than what binds next is still declined.
    space = MemberSpace(source_table="c", member_key="c.id", subject=("customers",))
    scored = FragmentMetric(
        name="gave_review_score",
        joins=(Join("reviews", "r", (JoinOn("r.cid", "c.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("r.review_score", Op.EQ, param="score"),),
        parameters={"score": MetricParameter("score", ParamType.ENTITY, entity_class="review_score")},
    )
    bought = FragmentMetric(
        name="bought_category",
        joins=(Join("items", "i", (JoinOn("i.cid", "c.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("i.category", Op.EQ, param="category"),),
        parameters={"category": MetricParameter("category", ParamType.ENTITY, entity_class="category")},
    )
    reg = MetricRegistry(space, MappingValueResolver({"1": "review_score", "toys": "category"})).add(scored).add(bought)
    r = match("how many customers gave a review score of 1", reg)
    assert isinstance(r, ResolvedCall), r
    assert [c.metric.name for c in r.conditions] == ["gave_review_score"]
    assert isinstance(match("how many customers gave a widget score of 1", reg), MatchDecline)
    assert isinstance(match("how many customers with a review score bought toys", reg), MatchDecline)
    assert isinstance(match("how many customers gave a review score", reg), MatchDecline)  # nothing confirms it


def test_two_metrics_taking_the_same_class_decline() -> None:
    space = MemberSpace(source_table="m", member_key="m.id", subject=("members",))

    def metric(name: str) -> FragmentMetric:
        return FragmentMetric(
            name=name,
            joins=(Join("t", "t", (JoinOn("t.mid", "m.id"),), Relationship.ONE_TO_MANY),),
            filters=(Filter("t.cat", Op.EQ, param="cat"),),
            parameters={"cat": MetricParameter("cat", ParamType.ENTITY, entity_class="category")},
        )

    reg = (
        MetricRegistry(space, MappingValueResolver({"toys": "category"})).add(metric("bought")).add(metric("returned"))
    )
    # "toys" could be bought OR returned — never pick by registration order.
    assert isinstance(match("how many toys members", reg), MatchDecline)


def test_bare_verb_trigger_without_its_fact_declines() -> None:
    # "members who follow": the predicate has no value and nothing after binds it.
    assert isinstance(match("members who follow", _coach_registry()), MatchDecline)


def test_comparison_on_a_category_declines() -> None:
    # "before premium" has no meaning — ordering applies to numbers (years), not categories.
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"plan": "m.plan", "year": "m.year"})
    reg = MetricRegistry(space, MappingValueResolver({"Premium": "plan", "2022": "year"}, {"premium": "Premium"}))
    assert isinstance(match("members before premium", reg), MatchDecline)
    assert isinstance(match("members before 2022", reg), ResolvedCall)


def test_domain_member_nouns_come_from_the_space_not_a_built_in_list() -> None:
    # "customers" is a subject only where the space says so: its member table's name or a
    # declared subject. A generic member word ("people") always is.
    by_table = MemberSpace(source_table="customers", member_key="c.id")
    undeclared = MemberSpace(source_table="accounts", member_key="a.id")
    assert isinstance(match("how many customers", MetricRegistry(by_table, SetValueResolver(set()))), ResolvedCall)
    assert isinstance(match("how many people", MetricRegistry(undeclared, SetValueResolver(set()))), ResolvedCall)
    assert isinstance(match("how many customers", MetricRegistry(undeclared, SetValueResolver(set()))), MatchDecline)


def test_camel_case_schema_names_are_matched_by_their_words() -> None:
    space = MemberSpace(
        source_table="c",
        member_key="c.id",
        dimensions={"lifetimeSpend": "c.lifetimeSpend"},
        subject=("customers",),
        numeric=("lifetimeSpend",),
    )
    r = match("customers with lifetime spend over 40", MetricRegistry(space, SetValueResolver(set())))
    assert isinstance(r, ResolvedCall), r
    assert [f.column for c in r.conditions for f in c.metric.filters] == ["c.lifetimeSpend"]
