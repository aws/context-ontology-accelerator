# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Decoding the one statement's cells into an answer or an execution-stage refusal.

Rows are injected as the engine would return them for the cells ``measure_sql`` projects.
Order of rules: group overflow, empty input, duplicates, missing dimension values,
values. Expected numbers come from a reference set of worked cases.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest
from coa_serve.tier1.measure_decode import AvgValue, GroupValue, MetricAnswer, decode_rows
from coa_serve.tier1.measure_sql import CompiledRead
from coa_serve.tier1.metric_types import ComposeRefusal, MeasureAgg, RefusalReason

pytestmark = pytest.mark.unit

D = Decimal


def _read(agg: MeasureAgg, grouped: bool = False, max_groups: int = 1000, scale: int | None = 8) -> CompiledRead:
    return CompiledRead("SELECT ...", agg, grouped, max_groups, scale if agg is MeasureAgg.AVG else None)


def _sum_row(total: object, n: int, rows: int, facts: int, **extra: object) -> dict[str, object]:
    return {"sum_value": total, "value_count": n, "row_count": rows, "fact_count": facts, **extra}


def _group(key: object, row: dict[str, object]) -> dict[str, object]:
    return {"is_total": 0, "group_key": key, **row}


def _total(row: dict[str, object]) -> dict[str, object]:
    return {"is_total": 1, "group_key": None, **row}


def _answer(compiled: CompiledRead, rows: list[dict[str, object]]) -> MetricAnswer:
    answer = decode_rows(compiled, rows)
    assert isinstance(answer, MetricAnswer), answer
    return answer


def _refusal(compiled: CompiledRead, rows: list[dict[str, object]]) -> RefusalReason:
    answer = decode_rows(compiled, rows)
    assert isinstance(answer, ComposeRefusal), answer
    return answer.reason


# --- ungrouped values ------------------------------------------------------------------


def test_sum_is_the_exact_sum_cell() -> None:
    assert _answer(_read(MeasureAgg.SUM), [_sum_row(D("180.00"), 3, 4, 4)]).value == D("180.00")


def test_large_sum_stays_exact() -> None:
    big = D("12345678901234567.89")
    assert str(_answer(_read(MeasureAgg.SUM), [_sum_row(big, 2, 2, 2)]).value) == "12345678901234567.89"


def test_avg_is_sum_over_value_count_at_the_declared_scale() -> None:
    answer = _answer(_read(MeasureAgg.AVG), [_sum_row(D("180.00"), 3, 4, 4)])
    assert answer.value == AvgValue(D("60.00000000"), D("180.00"), 3)
    assert str(answer.value.avg) == "60.00000000"


@pytest.mark.parametrize(
    ("total", "n", "scale", "avg"),
    [(D("30.01"), 3, 8, "10.00333333"), (D("20.05"), 2, 2, "10.02"), (D("20.07"), 2, 2, "10.04")],
)
def test_avg_rounds_half_even(total: Decimal, n: int, scale: int, avg: str) -> None:
    answer = _answer(_read(MeasureAgg.AVG, scale=scale), [_sum_row(total, n, n, n)])
    assert str(answer.value.avg) == avg


def test_avg_without_a_declared_scale_uses_input_scale_plus_six() -> None:
    answer = _answer(_read(MeasureAgg.AVG, scale=None), [_sum_row(D("30.00"), 1, 2, 2)])
    assert str(answer.value.avg) == "30.00000000"


@pytest.mark.parametrize("total", [2e16, 1.5e17, 3e20, 1.5e25, 1e30, 1.7976931348623157e308])
def test_avg_of_a_round_double_sum_keeps_the_digits_of_the_same_integer_sum(total: float) -> None:
    # A double's shortest repr writes a round value in exponent form ('2e+16'): its digits are the same.
    from_double = _answer(_read(MeasureAgg.AVG, scale=None), [_sum_row(total, 3, 3, 3)])
    named = int(D(repr(total)))  # the integer the double's repr writes, as the decoder reads it
    from_integer = _answer(_read(MeasureAgg.AVG, scale=None), [_sum_row(named, 3, 3, 3)])
    assert str(from_double.value.avg) == str(from_integer.value.avg)


@pytest.mark.parametrize(
    ("agg", "row", "value"),
    [
        (MeasureAgg.COUNT, {"fact_count": 4}, 4),
        (MeasureAgg.COUNT_DISTINCT, {"distinct_count": 2, "fact_count": 4}, 2),
        (MeasureAgg.MIN, {"min_value": D("30.00"), "row_count": 4, "fact_count": 4}, D("30.00")),
        (MeasureAgg.MAX, {"max_value": D("100.00"), "row_count": 4, "fact_count": 4}, D("100.00")),
        (MeasureAgg.MIN, {"min_value": 0.125, "row_count": 4, "fact_count": 4}, D("0.125")),
    ],
)
def test_other_aggregates(agg: MeasureAgg, row: dict[str, object], value: object) -> None:
    assert _answer(_read(agg), [row]).value == value


# --- Empty input -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("agg", "row", "value"),
    [
        (MeasureAgg.SUM, _sum_row(None, 0, 0, 0), None),
        (MeasureAgg.AVG, _sum_row(None, 0, 0, 0), AvgValue(None, None, 0)),
        (MeasureAgg.MIN, {"min_value": None, "row_count": 0, "fact_count": 0}, None),
        (MeasureAgg.MAX, {"max_value": None, "row_count": 0, "fact_count": 0}, None),
        (MeasureAgg.COUNT, {"fact_count": 0}, 0),
        (MeasureAgg.COUNT_DISTINCT, {"distinct_count": 0, "fact_count": 0}, 0),
    ],
)
def test_empty_input_gives_null_measures_and_zero_counts(
    agg: MeasureAgg, row: dict[str, object], value: object
) -> None:
    assert _answer(_read(agg), [row]).value == value


def test_zero_rows_ungrouped_decodes_as_no_facts() -> None:
    assert _answer(_read(MeasureAgg.SUM), []).value is None


@pytest.mark.parametrize("rows", [[], [_total(_sum_row(None, 0, 0, 0))]])
def test_grouped_empty_input_gives_no_groups(rows: list[dict[str, object]]) -> None:
    assert _answer(_read(MeasureAgg.SUM, grouped=True), rows).groups == ()


# --- A malformed count cell is never zero ---------------------------------------


@pytest.mark.parametrize("facts", [None, "4", 4.0, True, -1])
def test_malformed_fact_count_is_an_execution_error(facts: object) -> None:
    assert _refusal(_read(MeasureAgg.SUM), [_sum_row(D("1"), 1, 1, facts)]) is RefusalReason.MALFORMED_RESULT


@pytest.mark.parametrize("total", [D("NaN"), D("Infinity"), D("-Infinity"), float("nan"), float("inf")])
@pytest.mark.parametrize("agg", [MeasureAgg.SUM, MeasureAgg.AVG])
def test_a_non_finite_number_is_an_execution_error(agg: MeasureAgg, total: object) -> None:
    # A PostgreSQL numeric column can hold NaN and Infinity; neither is an exact decimal answer.
    assert _refusal(_read(agg), [_sum_row(total, 1, 1, 1)]) is RefusalReason.MALFORMED_RESULT


def test_grouped_row_with_a_bound_key_and_unbound_facts_is_an_execution_error() -> None:
    rows = [_total(_sum_row(D("180"), 3, 4, 4)), _group("East", _sum_row(D("30"), 1, 2, None))]
    assert _refusal(_read(MeasureAgg.SUM, grouped=True), rows) is RefusalReason.MALFORMED_RESULT


def test_more_than_one_ungrouped_row_is_an_execution_error() -> None:
    row = _sum_row(D("1"), 1, 1, 1)
    assert _refusal(_read(MeasureAgg.SUM), [row, row]) is RefusalReason.MALFORMED_RESULT


# --- duplicates -----------------------------------------------------------


@pytest.mark.parametrize("agg", [MeasureAgg.SUM, MeasureAgg.AVG, MeasureAgg.MIN, MeasureAgg.MAX])
def test_rows_above_facts_is_fan_out_detected(agg: MeasureAgg) -> None:
    row = _sum_row(D("1"), 5, 5, 3) if agg in (MeasureAgg.SUM, MeasureAgg.AVG) else {f"{agg}_value": D("1")}
    row |= {"row_count": 5, "fact_count": 3}
    assert _refusal(_read(agg), [row]) is RefusalReason.FAN_OUT_DETECTED


def test_grouped_within_group_duplicate_is_fan_out_detected() -> None:
    # Two customers rows with id C1 (both West) -> West rows 5, facts 3.
    rows = [
        _total(_sum_row(D("370"), 6, 7, 5)),
        _group("East", _sum_row(D("30"), 1, 2, 2)),
        _group("West", _sum_row(D("340"), 5, 5, 3)),
    ]
    assert _refusal(_read(MeasureAgg.SUM, grouped=True), rows) is RefusalReason.FAN_OUT_DETECTED


_M32 = [
    # C1 also in East; per group rows == facts, but West 2 + East 4 = 6 > 4 facts overall.
    _total({"row_count": 6, "fact_count": 4}),
    _group("East", {"row_count": 4, "fact_count": 4}),
    _group("West", {"row_count": 2, "fact_count": 2}),
]


@pytest.mark.parametrize("agg", [MeasureAgg.SUM, MeasureAgg.AVG])
def test_cross_group_duplicate_is_fan_out_detected_for_sum_and_avg(agg: MeasureAgg) -> None:
    rows = [r | {"sum_value": D("1"), "value_count": 1} for r in _M32]
    assert _refusal(_read(agg, grouped=True), rows) is RefusalReason.FAN_OUT_DETECTED


def test_min_is_not_cross_group_checked() -> None:
    values = [D("30.00"), D("30.00"), D("50.00")]
    rows = [r | {"min_value": v} for r, v in zip(_M32, values, strict=True)]
    answer = _answer(_read(MeasureAgg.MIN, grouped=True), rows)
    assert answer.groups == (GroupValue("East", D("30.00")), GroupValue("West", D("50.00")))


def test_count_of_facts_is_exempt_from_the_duplicate_check() -> None:
    rows = [_total({"fact_count": 4}), _group("East", {"fact_count": 4}), _group("West", {"fact_count": 2})]
    answer = _answer(_read(MeasureAgg.COUNT, grouped=True), rows)
    assert answer.groups == (GroupValue("East", 4), GroupValue("West", 2))


def test_count_distinct_is_exempt_from_the_duplicate_check() -> None:
    # COUNT(DISTINCT x) cannot be inflated by a duplicated fact, so a
    # fact in two groups (the shape above: East 4 + West 2 facts > 4 overall) still answers.
    rows = [
        _total({"distinct_count": 3, "fact_count": 4}),
        _group("East", {"distinct_count": 3, "fact_count": 4}),
        _group("West", {"distinct_count": 1, "fact_count": 2}),
    ]
    answer = _answer(_read(MeasureAgg.COUNT_DISTINCT, grouped=True), rows)
    assert answer.groups == (GroupValue("East", 3), GroupValue("West", 1))


# --- overflow first, missing values, grouped values ----------------------------------


def test_overflow_is_refused_before_any_duplicate_comparison() -> None:
    rows = [r | {"sum_value": D("1"), "value_count": 1} for r in _M32]
    assert _refusal(_read(MeasureAgg.SUM, grouped=True, max_groups=1), rows) is RefusalReason.ROW_LIMIT


def test_exactly_max_groups_is_served() -> None:
    rows = [_total(_sum_row(D("200"), 4, 5, 5)), _group("East", _sum_row(D("30"), 1, 2, 2))]
    rows.append(_group("West", _sum_row(D("170"), 3, 3, 3)))
    answer = _answer(_read(MeasureAgg.SUM, grouped=True, max_groups=2), rows)
    assert answer.groups == (GroupValue("East", D("30")), GroupValue("West", D("170")))


def test_the_null_key_group_counts_against_max_groups() -> None:
    cells = {"sum_value": D("1"), "value_count": 1, "row_count": 1, "fact_count": 1}
    keyed = [_group("East", cells), _group("West", cells)]
    rows = [_total(cells | {"row_count": 3, "fact_count": 3}), *keyed, _group(None, cells)]
    assert _refusal(_read(MeasureAgg.SUM, grouped=True, max_groups=2), rows) is RefusalReason.ROW_LIMIT
    answer = _answer(_read(MeasureAgg.SUM, grouped=True, max_groups=3), rows)
    assert [g.key for g in answer.groups] == ["East", "West", None]


def test_a_fact_without_a_dimension_value_is_a_group_of_its_own() -> None:
    # C5 has no region, so O9 lands in the NULL-key group: shown as its own group, as SQL GROUP BY does.
    cells = {"sum_value": D("1"), "value_count": 1, "min_value": D("1"), "row_count": 1}
    rows = [
        _total(cells | {"row_count": 5, "fact_count": 5}),
        _group("East", cells | {"row_count": 2, "fact_count": 2}),
        _group("West", cells | {"row_count": 2, "fact_count": 2}),
        _group(None, cells | {"fact_count": 1}),
    ]
    answer = _answer(_read(MeasureAgg.SUM, grouped=True), rows)
    assert answer.groups == (GroupValue("East", D("1")), GroupValue("West", D("1")), GroupValue(None, D("1")))
    assert _answer(_read(MeasureAgg.COUNT, grouped=True), rows).groups == (
        GroupValue("East", 2),
        GroupValue("West", 2),
        GroupValue(None, 1),
    )
    assert _answer(_read(MeasureAgg.MIN, grouped=True), rows).groups[-1] == GroupValue(None, D("1"))


def test_grouped_avg_values() -> None:
    rows = [
        _total(_sum_row(D("180.00"), 3, 4, 4)),
        _group("East", _sum_row(D("30.00"), 1, 2, 2)),
        _group("West", _sum_row(D("150.00"), 2, 2, 2)),
    ]
    answer = _answer(_read(MeasureAgg.AVG, grouped=True), rows)
    assert answer.groups == (
        GroupValue("East", AvgValue(D("30.00000000"), D("30.00"), 1)),
        GroupValue("West", AvgValue(D("75.00000000"), D("150.00"), 2)),
    )


@pytest.mark.parametrize("agg", [MeasureAgg.SUM, MeasureAgg.MIN])
def test_groups_without_the_total_row_are_malformed(agg: MeasureAgg) -> None:
    cells = {"sum_value": D("1"), "value_count": 1, "min_value": D("1"), "row_count": 2, "fact_count": 2}
    rows = [_group("East", cells), _group("West", cells)]
    assert _refusal(_read(agg, grouped=True), rows) is RefusalReason.MALFORMED_RESULT


def test_a_fact_without_a_time_value_refuses_incomplete_dimension_as_on_graph() -> None:
    # Grouped by a time grain with no timeRange, an untimed order has no month: graph refuses it, so SQL does too.
    cells = {"sum_value": D("1"), "value_count": 1, "row_count": 1, "fact_count": 1}
    rows = [_total(cells | {"row_count": 2, "fact_count": 2}), _group("2026-01-01", cells), _group(None, cells)]
    monthly = dataclasses.replace(_read(MeasureAgg.SUM, grouped=True), grain="MONTH")
    assert _refusal(monthly, rows) is RefusalReason.INCOMPLETE_DIMENSION
