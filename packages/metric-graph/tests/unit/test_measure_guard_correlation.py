# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A segment filter may use only the segment's own variables, the
guard is bound to the requested segments, and the decoder refuses results outside the registered contract."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import ID, request, write_fixture

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_models import MeasureCell, MeasureRows
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

SEGMENT_TAIL = f"?c0_v0 <https://example.test/fm/schema/target> <{ID}jazz> . }}"
CORRELATIONS = {
    "filter on the outer fact": f"FILTER (?f != <{ID}O1>) }}",
    "filter on the outer value": "FILTER (isNumeric(?v) && ?v > 50) }",
    "filter on an unbound variable": "FILTER (?nowhere = 1) }",
}


@pytest.mark.parametrize("name", sorted(CORRELATIONS))
@pytest.mark.parametrize("group_by", [None, "region"])
def test_a_segment_filter_on_outer_variables_refuses(tmp_path: Path, name: str, group_by: str | None) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    item = compile_measure(metrics, sources, catalog, request("sum_amount", group_by=group_by))
    query = item.query.replace(SEGMENT_TAIL, SEGMENT_TAIL[:-1] + CORRELATIONS[name], 1)
    assert query != item.query
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "final_query_shape")


def test_dropping_the_requested_segment_refuses(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    item = compile_measure(metrics, sources, catalog, request("sum_amount"))
    start = item.query.index("    FILTER EXISTS")
    end = item.query.index("\n", start)
    query = item.query[:start] + item.query[end + 1 :]
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    assert caught.value.payload.code == "final_query_shape"


def lit(value: str) -> MeasureCell:
    return MeasureCell(kind="literal", value=value)


NONE = MeasureCell(kind="unbound")
COLUMNS = ("d", "sum", "n", "rows", "facts", "nonNumeric", "invalid", "allFacts", "anyFacts", "anyInvalid")
TOTALS = (NONE,) * 7 + (lit("3"), lit("3"), lit("0"))


def group(key: str, facts: str) -> tuple[MeasureCell, ...]:
    return (lit(key), lit("10"), lit(facts), lit(facts), lit(facts), lit("0"), lit("0"), NONE, NONE, NONE)


MALFORMED = {
    "duplicate group key": (COLUMNS, (TOTALS, group("East", "1"), group("East", "1"))),
    "group facts below allFacts": (COLUMNS, (TOTALS, group("East", "1"))),
    "totals row with a group cell bound": (COLUMNS, ((NONE, lit("5"), *TOTALS[2:]), group("East", "3"))),
    "columns differ from the projection": (COLUMNS[:-1] + ("extra",), (TOTALS, group("East", "3"))),
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
def test_grouped_results_outside_the_contract_are_malformed(tmp_path: Path, name: str) -> None:
    columns, rows = MALFORMED[name]
    metrics, sources, catalog = write_fixture(tmp_path)

    def injected(path: str, query: str) -> MeasureRows:
        return MeasureRows(columns=columns, rows=rows)

    result = execute_measure(metrics, sources, catalog, request("sum_amount", group_by="region"), operation=injected)
    assert (result["status"], result["code"]) == ("malformed", "malformed_result")
