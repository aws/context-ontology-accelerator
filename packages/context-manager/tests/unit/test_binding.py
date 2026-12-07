# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the binding invariants — directly, with no spaCy and no matcher loop."""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher.spacy import binding, matcher
from coa_serve.tier1.metric_types import (
    Condition,
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    Op,
    Polarity,
)
from coa_serve.tier1.values import MappingValueResolver, ResolvedValue

pytestmark = pytest.mark.unit

_SPACE = MemberSpace(
    source_table="m",
    member_key="m.id",
    dimensions={"age": "m.age", "signup_year": "m.signup_year", "country": "m.country"},
    numeric=("age",),
)


def _resolve(mapping: dict[str, str]):
    def resolve(tokens: list[str]) -> ResolvedValue | None:
        label = " ".join(tokens)
        return ResolvedValue(label, mapping[label], len(tokens)) if label in mapping else None

    return resolve


def test_range_column_binds_value_class_and_never_guesses() -> None:
    resolve = _resolve({"2021": "signup_year"})
    assert binding.range_column("2021", resolve, _SPACE) == "m.signup_year"  # value's class
    assert binding.range_column("18", resolve, _SPACE) is None  # unknown number: no column


def test_range_condition_is_single_condition_with_all_bounds() -> None:
    cond = binding.range_condition("m.age", [(Op.GTE, 18), (Op.LTE, 34)], exclude=True)
    assert cond.polarity is Polarity.EXCLUDE
    assert [(f.op, f.value) for f in cond.metric.filters] == [(Op.GTE, 18), (Op.LTE, 34)]


def test_as_number_rejects_words() -> None:
    assert binding.as_number("25") == 25
    assert binding.as_number("0.5") == 0.5
    assert binding.as_number("twenty") is None


def test_a_trigger_cannot_disambiguate_a_number_into_a_partial_plan_name() -> None:
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"plan": "m.plan", "other": "m.other"})
    values = MappingValueResolver({}, by_class={"2": {"plan": "Plan 2", "other": "Other 2"}})
    registry = matcher.MetricRegistry(space, values)
    value, _ = matcher._read_value(["2"], [matcher.Role.CONTENT], 0, registry, expected=("plan",))
    assert value is None


@pytest.mark.parametrize("token", ["2", "2-4", "2+", "2.5-4.5", "2.5+"])
def test_a_standalone_number_or_range_cannot_bind_a_partial_plan_name(token: str) -> None:
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"plan": "m.plan"})
    values = MappingValueResolver(
        {"Plan 2": "plan", "Plan 2.5": "plan"},
        synonyms={"2": "Plan 2", "2+": "Plan 2", "2.5": "Plan 2.5", "2.5+": "Plan 2.5"},
    )
    registry = matcher.MetricRegistry(space, values)
    assert matcher._bind_standalone([token], [matcher.Role.CONTENT], 0, registry, False) is None


def test_an_actual_numeric_value_and_a_complete_digit_leading_name_still_bind() -> None:
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"code": "m.code"})
    registry = matcher.MetricRegistry(
        space,
        MappingValueResolver(
            {"2": "code", "0.5": "code", "2 Broke Girls": "code"}, synonyms={"2 broke girls": "2 Broke Girls"}
        ),
    )
    for tokens, expected in [(["2"], "2"), (["0.5"], "0.5"), (["2", "broke", "girls"], "2 Broke Girls")]:
        result = matcher._bind_standalone(tokens, [matcher.Role.CONTENT] * len(tokens), 0, registry, False)
        assert result is not None
        assert result[0].metric.filters[0].value == expected


def test_a_comparison_never_uses_the_first_bound_of_an_unbound_range() -> None:
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"signup_year": "m.signup_year"})
    registry = matcher.MetricRegistry(space, MappingValueResolver({"2": "signup_year"}))
    roles = [matcher.Role.RANGE, matcher.Role.CONTENT]
    assert matcher._try_comparison(["before", "2-4"], roles, 0, registry, False) is None
    result = matcher._try_comparison(["before", "2"], roles, 0, registry, False)
    assert result is not None
    assert result[0][0].metric.filters[0] == Filter("m.signup_year", Op.LT, value=2)


@pytest.mark.parametrize("tokens", [["2"], ["studio", "2"]])
def test_joined_fact_qualifiers_require_the_complete_stored_name(tokens: list[str]) -> None:
    join = Join("workouts", "w", (JoinOn("w.mid", "m.id"),))
    space = MemberSpace(
        source_table="m",
        member_key="m.id",
        dimensions={"studio_city": "w.studio_city"},
        dimension_joins={"studio_city": join},
    )
    metric = FragmentMetric(name="does_activity", joins=(join,))
    values = MappingValueResolver({"Studio 2": "studio_city"}, synonyms={"2": "Studio 2", "studio 2": "Studio 2"})
    registry = matcher.MetricRegistry(space, values)
    texts = ["workouts", "in", *tokens]
    roles = [matcher.Role.CONTENT, matcher.Role.PREP, *([matcher.Role.CONTENT] * len(tokens))]
    wtoks = [
        matcher._WTok(text, pos, False, False, False)
        for text, pos in zip(texts, ["NOUN", "ADP", *(["PROPN"] * len(tokens))], strict=True)
    ]
    result = matcher._try_fact_existence(wtoks, texts, roles, 0, registry, metric)
    if tokens == ["2"]:
        assert result is None or (result[0].filters == () and result[1] == 1)
    else:
        assert result is not None
        assert result[0].filters == (Filter("w.studio_city", Op.EQ, value="Studio 2"),)
        assert result[1] == len(texts)


def _attr(column: str, value: str) -> Condition:
    return Condition(FragmentMetric(name=f"attr:{column}", filters=(Filter(column, Op.EQ, value=value),)))


def test_same_dim_conflict_only_for_same_member_column() -> None:
    existing = [_attr("m.country", "uk")]
    assert binding.same_dim_conflict(existing, _attr("m.country", "germany")) is True  # two countries
    assert binding.same_dim_conflict(existing, _attr("m.plan", "elite")) is False  # different column


def _fact(
    table: str, alias: str, column: str, value: str, polarity: Polarity = Polarity.INCLUDE, name: str = ""
) -> Condition:
    return Condition(
        FragmentMetric(
            name=name or f"fact:{column}",
            joins=(Join(table, alias, (JoinOn(f"{alias}.mid", "m.id"),)),),
            filters=(Filter(column, Op.EQ, value=value),),
        ),
        polarity=polarity,
    )


def test_merge_colocates_orthogonal_attributes_on_one_row() -> None:
    prev = _fact("workouts", "wa", "wa.activity", "yoga")
    city = _fact("workouts", "w", "w.studio_city", "paris", name="attr:studio_city")
    merged = binding.merge_fact_condition([prev], city)
    assert merged is not None
    assert {f.column for f in merged.metric.filters} == {"wa.activity", "wa.studio_city"}


def test_merge_refuses_same_column_and_mixed_polarity() -> None:
    prev = _fact("workouts", "wa", "wa.activity", "yoga")
    # same column (two activities) can't co-locate on one row
    assert binding.merge_fact_condition([prev], _fact("workouts", "w", "w.activity", "boxing")) is None
    # mixed polarity (positive + excluded) must not merge
    excl = _fact("workouts", "w", "w.studio_city", "paris", polarity=Polarity.EXCLUDE, name="attr:studio_city")
    assert binding.merge_fact_condition([prev], excl) is None


def test_merge_never_folds_two_governed_metric_conditions() -> None:
    # "ordered beverages and seafood": two conditions of the same governed metric are two
    # independent facts — merging would drop one value and mis-alias the filter.
    prev = _fact("orders", "o", "cat.categoryname", "beverages", name="ordered_category")
    new = _fact("orders", "o", "cat.categoryname", "seafood", name="ordered_category")
    assert binding.merge_fact_condition([prev], new) is None


def test_merge_lands_on_matching_table_join_not_first_join() -> None:
    # Multi-join metric: the attribute's table is the 2nd join, so it must remap to that alias.
    prev = Condition(
        FragmentMetric(
            name="does_activity",
            joins=(
                Join("members_ext", "mx", (JoinOn("mx.mid", "m.id"),)),
                Join("workouts", "wa", (JoinOn("wa.mid", "m.id"),)),
            ),
            filters=(Filter("wa.activity", Op.EQ, value="yoga"),),
        )
    )
    city = _fact("workouts", "w", "w.studio_city", "paris", name="attr:studio_city")
    merged = binding.merge_fact_condition([prev], city)
    assert merged is not None
    assert "wa.studio_city" in {f.column for f in merged.metric.filters}


@pytest.mark.parametrize("name", ["customer_state", "customerState", "CustomerState", "customer-state"])
def test_identifier_words_ignore_casing_convention(name: str) -> None:
    assert binding.identifier_words(name) == ["customer", "state"]


@pytest.mark.parametrize("a,b", [("soccermom", "soccermoms"), ("box", "boxes"), ("category", "categories")])
def test_token_equality_tolerates_regular_plurals(a: str, b: str) -> None:
    assert binding._tok_eq(a, b) and binding._tok_eq(b, a)


@pytest.mark.parametrize("stored, token, accepted", [("Plan 2", "2", False), ("2", "2", True)])
def test_a_metric_trigger_in_the_value_slot_checks_numeric_identity(stored: str, token: str, accepted: bool) -> None:
    space = MemberSpace(source_table="m", member_key="m.id", dimensions={"plan": "m.plan"})
    values = MappingValueResolver({stored: "plan"}, synonyms={token: stored})
    registry = matcher.MetricRegistry(space, values).add(FragmentMetric(name="people"), triggers=("2 people",))
    texts = [token, "people"]
    roles = [matcher.Role.CONTENT, matcher.Role.CONTENT]
    assert registry.match_at(texts, 0) is not None
    assert matcher._content_end(texts, roles, 0, registry) == 0
    result, end = matcher._read_value(texts, roles, 0, registry, expected=("plan",))
    if accepted:
        assert result == ResolvedValue(stored, "plan", 1)
        assert end == 1
    else:
        assert result is None
        assert end == 0
