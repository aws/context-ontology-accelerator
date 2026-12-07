# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On SQL, an unbound or malformed count cell is an execution error, never zero.

For every aggregate, each count cell its statement projects (fact_count, row_count, distinct_count and AVG's
value_count) is injected unbound, as text, as a float, as a boolean or negative, in an ungrouped row and in a group
row next to a bound key. The decoder refuses malformed_result every time; it never reads the cell as 0 and never
returns an empty answer. The end-to-end metric-read cases exercise the same refusal.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_serve.tier1.measure_decode import decode_rows
from coa_serve.tier1.measure_sql import CompiledRead
from coa_serve.tier1.metric_types import ComposeRefusal, MeasureAgg, RefusalReason

pytestmark = pytest.mark.unit

_ROW: dict[str, object] = {
    "sum_value": Decimal("180.00"),
    "value_count": 3,
    "row_count": 4,
    "fact_count": 4,
    "distinct_count": 2,
    "min_value": Decimal("20.00"),
    "max_value": Decimal("100.00"),
}
# aggregate -> the count cells its compiled statement projects and the decoder reads
_COUNT_CELLS = {
    MeasureAgg.COUNT: ("fact_count",),
    MeasureAgg.COUNT_DISTINCT: ("distinct_count", "fact_count"),
    MeasureAgg.SUM: ("row_count", "fact_count"),
    MeasureAgg.AVG: ("value_count", "row_count", "fact_count"),
    MeasureAgg.MIN: ("row_count", "fact_count"),
    MeasureAgg.MAX: ("row_count", "fact_count"),
}
_CASES = [(agg, cell) for agg, cells in _COUNT_CELLS.items() for cell in cells]
_MALFORMED = pytest.mark.parametrize("bad", [None, "4", 4.0, True, -1], ids=["unbound", "text", "float", "bool", "neg"])


def _read(agg: MeasureAgg, grouped: bool) -> CompiledRead:
    return CompiledRead("SELECT ...", agg, grouped, 1000, 8 if agg is MeasureAgg.AVG else None)


def _decode(agg: MeasureAgg, rows: list[dict[str, object]], grouped: bool) -> object:
    return decode_rows(_read(agg, grouped), rows)


@pytest.mark.parametrize("agg", _COUNT_CELLS)
def test_well_formed_cells_answer(agg: MeasureAgg) -> None:
    assert not isinstance(_decode(agg, [dict(_ROW)], grouped=False), ComposeRefusal)


@_MALFORMED
@pytest.mark.parametrize(("agg", "cell"), _CASES, ids=[f"{a}-{c}" for a, c in _CASES])
def test_a_malformed_count_cell_refuses_ungrouped(agg: MeasureAgg, cell: str, bad: object) -> None:
    answer = _decode(agg, [{**_ROW, cell: bad}], grouped=False)
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.MALFORMED_RESULT, answer


@_MALFORMED
@pytest.mark.parametrize(("agg", "cell"), _CASES, ids=[f"{a}-{c}" for a, c in _CASES])
def test_a_malformed_count_cell_next_to_a_bound_key_refuses_grouped(agg: MeasureAgg, cell: str, bad: object) -> None:
    rows = [{"is_total": 1, "group_key": None, **_ROW}, {"is_total": 0, "group_key": "East", **_ROW, cell: bad}]
    answer = _decode(agg, rows, grouped=True)
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.MALFORMED_RESULT, answer


# Each count cell is read on every row, the total row included, even when the
# row has no facts.
_CHECKED = [(agg, cell) for agg, cells in _COUNT_CELLS.items() for cell in cells if cell != "fact_count"]
_CHECKED_IDS = [f"{a}-{c}" for a, c in _CHECKED]
_EMPTY = {**_ROW, "fact_count": 0, "value_count": 0, "distinct_count": 0, "row_count": 0}
_NO_FACTS = [pytest.param(agg, cell, id=f"{agg}-{cell}") for agg, cell in _CHECKED]


@_MALFORMED
@pytest.mark.parametrize(("agg", "cell"), _NO_FACTS)
def test_a_malformed_count_cell_on_a_row_with_no_facts_refuses(agg: MeasureAgg, cell: str, bad: object) -> None:
    answer = _decode(agg, [{**_EMPTY, cell: bad}], grouped=False)
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.MALFORMED_RESULT, answer


@_MALFORMED
@pytest.mark.parametrize(("agg", "cell"), _CHECKED, ids=_CHECKED_IDS)
def test_a_malformed_count_cell_in_the_grouped_total_row_refuses(agg: MeasureAgg, cell: str, bad: object) -> None:
    rows = [{"is_total": 1, "group_key": None, **_ROW, cell: bad}, {"is_total": 0, "group_key": "East", **_ROW}]
    answer = _decode(agg, rows, grouped=True)
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.MALFORMED_RESULT, answer
