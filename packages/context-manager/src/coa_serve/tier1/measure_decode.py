# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Decode the cells of a compiled metric read into an answer (MEASURES section 4).

The rules run in a fixed order, each before the next can see the data:

1. group overflow: more keyed groups than ``maxGroups`` is ``row_limit``, because a
   truncated group set would under-count every later comparison;
2. empty input: no facts is no groups, or null SUM/AVG/MIN/MAX and zero counts;
3. duplicates: a group whose row count exceeds its distinct-fact count is
   ``fan_out_detected`` for SUM, AVG, MIN and MAX; for SUM and AVG, so are per-group fact
   counts that add up to more than the total row's (a fact in two groups);
4. missing values: a NULL-key group means facts without the dimension value, which is
   ``incomplete_dimension``, never a group;
5. values: SUM and the extrema as returned, COUNTs as integers, AVG divided here.

A count cell that is not a non-negative integer is ``malformed_result``, never 0.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

from coa_serve.tier1.measure_sql import CompiledRead
from coa_serve.tier1.metric_types import ComposeRefusal, MeasureAgg, RefusalReason

Row = Mapping[str, object]

_CHECKED = frozenset({MeasureAgg.SUM, MeasureAgg.AVG, MeasureAgg.MIN, MeasureAgg.MAX})
_CROSS_CHECKED = frozenset({MeasureAgg.SUM, MeasureAgg.AVG})
_AVG_EXTRA_DIGITS = 6


@dataclass(frozen=True)
class AvgValue:
    """An average with the exact components it was divided from."""

    avg: Decimal | None
    sum: Decimal | None
    count: int


@dataclass(frozen=True)
class GroupValue:
    """One group's key and value."""

    key: object
    value: object


@dataclass(frozen=True)
class MetricAnswer:
    """An ungrouped ``value`` or grouped ``groups`` (in the statement's key order)."""

    value: object = None
    groups: tuple[GroupValue, ...] | None = None
    overlap: bool = False


class _Malformed(Exception):
    """A result cell the decoder cannot read as the compiled shape promised."""


def _count(row: Row, cell: str) -> int:
    value = row.get(cell)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _Malformed(f"{cell} is {value!r}, not a non-negative integer")
    return value


def _exact(value: object) -> Decimal | None:
    """An engine number as an exact Decimal; a double is read through its shortest repr."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise _Malformed(f"{value!r} is not a number")
    if isinstance(value, (int, float, Decimal)):
        exact = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
        if not exact.is_finite():
            raise _Malformed(f"{value!r} is not a finite number")
        return exact
    raise _Malformed(f"{value!r} is not a number")


def _divide(total: Decimal, count: int, scale: int | None) -> Decimal:
    # An exponent above zero (a round double's '2E+16') has no fraction digits: never round into the integer part.
    places = scale if scale is not None else max(0, -int(total.as_tuple().exponent)) + _AVG_EXTRA_DIGITS
    with localcontext() as ctx:
        integer_digits = len(total.as_tuple().digits) + max(0, int(total.as_tuple().exponent))
        ctx.prec = max(28, integer_digits + places + 2)
        return (total / count).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


def _avg(row: Row, scale: int | None) -> AvgValue:
    total, n = _exact(row.get("sum_value")), _count(row, "value_count")
    if total is None or n == 0:
        return AvgValue(None, None, 0)
    return AvgValue(_divide(total, n, scale), total, n)


def _value(compiled: CompiledRead, row: Row) -> object:
    """The answer cell(s) of one row, null for SUM/AVG/MIN/MAX over no facts."""
    agg, facts = compiled.agg, _count(row, "fact_count")
    if agg is MeasureAgg.COUNT:
        return facts
    if agg is MeasureAgg.COUNT_DISTINCT:
        return _count(row, "distinct_count")
    if agg is MeasureAgg.AVG:
        return _avg(row, compiled.scale) if facts else AvgValue(None, None, 0)
    if facts == 0:
        return None
    return _exact(row.get("sum_value" if agg is MeasureAgg.SUM else f"{agg}_value"))


# The count cells each aggregate's statement projects and the decoder reads (measure_sql._cells).
_COUNT_CELLS = {
    MeasureAgg.COUNT: ("fact_count",),
    MeasureAgg.COUNT_DISTINCT: ("distinct_count", "fact_count"),
    MeasureAgg.SUM: ("row_count", "fact_count"),
    MeasureAgg.AVG: ("value_count", "row_count", "fact_count"),
    MeasureAgg.MIN: ("row_count", "fact_count"),
    MeasureAgg.MAX: ("row_count", "fact_count"),
}


def _check_counts(agg: MeasureAgg, rows: Sequence[Row]) -> None:
    """Every projected count cell of every row, the total row included, is a non-negative integer."""
    for row in rows:
        for cell in _COUNT_CELLS[agg]:
            _count(row, cell)


def _duplicated(compiled: CompiledRead, row: Row) -> bool:
    return compiled.agg in _CHECKED and _count(row, "row_count") != _count(row, "fact_count")


def _decode_ungrouped(compiled: CompiledRead, rows: Sequence[Row]) -> MetricAnswer | ComposeRefusal:
    if len(rows) > 1:
        raise _Malformed(f"{len(rows)} rows for an ungrouped read")
    if not rows:
        return MetricAnswer(value=_value(compiled, {"fact_count": 0, "value_count": 0, "distinct_count": 0}))
    row = rows[0]
    if _count(row, "fact_count") and _duplicated(compiled, row):
        return ComposeRefusal(RefusalReason.FAN_OUT_DETECTED, "a fact was reached more than once")
    return MetricAnswer(value=_value(compiled, row))


def _split_total(rows: Sequence[Row]) -> tuple[Row | None, list[Row]]:
    """The GROUPING SETS total row and the group rows; groups never come without their total."""
    totals = [r for r in rows if r.get("is_total") == 1]
    if len(totals) > 1 or any(r.get("is_total") not in (0, 1) for r in rows) or (rows and not totals):
        raise _Malformed("the grouped result does not carry one total row")
    return (totals[0] if totals else None), [r for r in rows if r.get("is_total") == 0]


def _grouped_refusal(compiled: CompiledRead, total: Row | None, groups: list[Row]) -> ComposeRefusal | None:
    """Overflow, then duplicates, then missing values; None when the groups can be answered."""
    if sum(1 for g in groups if g.get("group_key") is not None) > compiled.max_groups:
        return ComposeRefusal(RefusalReason.ROW_LIMIT, f"more than {compiled.max_groups} groups")
    facts = [_count(g, "fact_count") for g in groups]
    if any(_duplicated(compiled, g) for g in groups):
        return ComposeRefusal(RefusalReason.FAN_OUT_DETECTED, "a fact was reached more than once in a group")
    overall = _count(total, "fact_count") if total is not None else sum(facts)
    if compiled.agg in _CROSS_CHECKED and sum(facts) > overall:
        return ComposeRefusal(RefusalReason.FAN_OUT_DETECTED, f"groups hold {sum(facts)} facts of {overall}")
    if any(g.get("group_key") is None for g in groups):
        return ComposeRefusal(RefusalReason.INCOMPLETE_DIMENSION, "some facts have no value for the dimension")
    return None


def _decode_grouped(compiled: CompiledRead, rows: Sequence[Row]) -> MetricAnswer | ComposeRefusal:
    total, groups = _split_total(rows)
    if not groups:
        if total is not None and _count(total, "fact_count"):
            raise _Malformed("facts with no group rows")
        return MetricAnswer(groups=())
    refusal = _grouped_refusal(compiled, total, groups)
    if refusal is not None:
        return refusal
    return MetricAnswer(groups=tuple(GroupValue(g["group_key"], _value(compiled, g)) for g in groups))


def _decode_member_counts(compiled: CompiledRead, rows: Sequence[Row]) -> MetricAnswer | ComposeRefusal:
    """Distinct members, ungrouped or grouped; grouped counts must cover the cohort.

    A single-valued dimension's keyed groups must add up to the ungrouped total of the same
    statement; a NULL-key group (members without a value) never counts as a group. A declared
    multi-valued dimension counts a member in each of its groups and reports the overlap.
    """
    if not compiled.grouped:
        if len(rows) > 1:
            raise _Malformed(f"{len(rows)} rows for an ungrouped read")
        return MetricAnswer(value=_count(rows[0], "member_count") if rows else 0)
    total, groups = _split_total(rows)
    keyed = [g for g in groups if g.get("group_key") is not None]
    if len(keyed) > compiled.max_groups:
        return ComposeRefusal(RefusalReason.ROW_LIMIT, f"more than {compiled.max_groups} groups")
    members = _count(total, "member_count") if total is not None else 0
    counts = [_count(g, "member_count") for g in groups]
    if not groups:
        if members:
            raise _Malformed("members with no group rows")
        return MetricAnswer(groups=())
    covered = sum(_count(g, "member_count") for g in keyed)
    if len(keyed) < len(groups) or (not compiled.overlap and covered != members):
        return ComposeRefusal(RefusalReason.INCOMPLETE_DIMENSION, f"groups hold {covered} of {members} members")
    values = tuple(GroupValue(g["group_key"], n) for g, n in zip(groups, counts, strict=True))
    return MetricAnswer(groups=values, overlap=compiled.overlap)


def decode_rows(compiled: CompiledRead, rows: Sequence[Row]) -> MetricAnswer | ComposeRefusal:
    """Decode ``rows`` of ``compiled``, or refuse with an execution-stage reason."""
    try:
        if compiled.agg is None:
            return _decode_member_counts(compiled, rows)
        if compiled.as_of and rows and rows[0].get("as_of") is None:
            rows = []  # only undated snapshots: there is no as-of point, so no facts
        _check_counts(compiled.agg, rows)
        return _decode_grouped(compiled, rows) if compiled.grouped else _decode_ungrouped(compiled, rows)
    except _Malformed as err:
        return ComposeRefusal(RefusalReason.MALFORMED_RESULT, str(err))
