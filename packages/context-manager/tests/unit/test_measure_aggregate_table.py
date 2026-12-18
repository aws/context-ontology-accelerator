# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The metric read renders and decodes an aggregate from its row of the aggregate table, never its name.

The six served aggregates keep today's cells byte for byte; an unserved row renders from its properties alone,
and an inexact one is refused on the governed route.
"""

from __future__ import annotations

import pytest
from coa_common.governed_model.aggregates import TABLE
from coa_serve.tier1.measure_decode import count_cells
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, aggregate_cells, aggregate_refusal, compile_read
from coa_serve.tier1.metric_types import MeasureAgg, MetricRead, RefusalReason

from .test_metric_read_sql import CATALOG

pytestmark = pytest.mark.unit

FACTS = "COUNT(DISTINCT f.id) AS fact_count"
SUM_CELLS = f"SUM(f.v) AS sum_value, COUNT(f.v) AS value_count, COUNT(*) AS row_count, {FACTS}"
CELLS = {
    MeasureAgg.COUNT: FACTS,
    MeasureAgg.COUNT_DISTINCT: f"COUNT(DISTINCT f.v) AS distinct_count, {FACTS}",
    MeasureAgg.SUM: SUM_CELLS,
    MeasureAgg.AVG: SUM_CELLS,
    MeasureAgg.MIN: f"MIN(f.v) AS min_value, COUNT(*) AS row_count, {FACTS}",
    MeasureAgg.MAX: f"MAX(f.v) AS max_value, COUNT(*) AS row_count, {FACTS}",
}
COUNT_CELLS = {
    MeasureAgg.COUNT: ("fact_count",),
    MeasureAgg.COUNT_DISTINCT: ("distinct_count", "fact_count"),
    MeasureAgg.SUM: ("row_count", "fact_count"),
    MeasureAgg.AVG: ("value_count", "row_count", "fact_count"),
    MeasureAgg.MIN: ("row_count", "fact_count"),
    MeasureAgg.MAX: ("row_count", "fact_count"),
}


@pytest.mark.parametrize("agg", list(MeasureAgg))
def test_a_served_aggregate_keeps_its_cells(agg: MeasureAgg) -> None:
    assert aggregate_cells(TABLE[agg.name], "f.v", "f.id") == CELLS[agg]


@pytest.mark.parametrize("agg", list(MeasureAgg))
def test_the_decoder_checks_the_count_cells_the_row_projects(agg: MeasureAgg) -> None:
    assert count_cells(TABLE[agg.name]) == COUNT_CELLS[agg]


def test_an_unserved_row_renders_from_its_properties() -> None:
    assert aggregate_cells(TABLE["STDDEV_SAMP"], "f.v", "f.id") == (
        f"STDDEV_SAMP(f.v) AS stddev_samp_value, COUNT(*) AS row_count, {FACTS}"
    )
    assert count_cells(TABLE["STDDEV_SAMP"]) == ("row_count", "fact_count")


@pytest.mark.parametrize("name", sorted(name for name, row in TABLE.items() if not row.exact))
def test_an_inexact_aggregate_is_refused(name: str) -> None:
    refusal = aggregate_refusal(TABLE[name], "decimal", "m")
    assert refusal is not None and refusal.reason is RefusalReason.INEXACT_MEASURE_TYPE


@pytest.mark.parametrize(
    ("name", "datatype", "refused"),
    [
        ("SUM", "double", True),
        ("AVG", "real", True),
        ("SUM", "decimal", False),
        ("AVG", "integer", False),
        ("MIN", "double", False),
        ("MAX", "float", False),
        ("COUNT_DISTINCT", "double", False),
        ("COUNT", None, False),
    ],
)
def test_arithmetic_over_an_inexact_type_is_refused(name: str, datatype: str | None, refused: bool) -> None:
    refusal = aggregate_refusal(TABLE[name], datatype, "m")
    assert (refusal is not None and refusal.reason is RefusalReason.INEXACT_MEASURE_TYPE) is refused


@pytest.mark.parametrize(
    "cell",
    [
        "AVG(f.amount) AS sum_value",
        "STDDEV_SAMP(f.amount) AS sum_value",
        "STDDEV_SAMP(f.amount) AS stddev_samp_value",
        "APPROX_DISTINCT(f.amount) AS sum_value",
        "MAX(f.amount) AS sum_value",
        "MIN(f.amount) AS max_value",
    ],
)
def test_the_guard_admits_only_cells_the_compiler_renders(cell: str) -> None:
    compiled = compile_read(MetricRead("customer", "sum_amount"), CATALOG)
    assert isinstance(compiled, CompiledRead), compiled
    swapped = compiled.sql.replace("SUM(f.amount) AS sum_value", cell)
    assert swapped != compiled.sql
    assert measure_shape_error(swapped, CATALOG) is not None


@pytest.mark.parametrize("group_by", [None, "customers.region"])
@pytest.mark.parametrize(
    "name", ["sum_amount", "min_amount", "max_amount", "avg_amount", "order_count", "product_count"]
)
def test_the_guard_admits_the_compiled_value_cells(name: str, group_by: str | None) -> None:
    compiled = compile_read(MetricRead("customer", name, group_by=group_by), CATALOG)
    assert isinstance(compiled, CompiledRead), compiled
    assert measure_shape_error(compiled.sql, CATALOG) is None, name
