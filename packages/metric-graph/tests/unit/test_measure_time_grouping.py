# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Graph grouping by a time grain with the SQL semantics: buckets truncated in the metric's
timezone, keys formatted as on SQL (YYYY-MM-DD, YYYY-MM, YYYY-"Q"Q, YYYY), the grain reported, and the bucket table
bound by the guard. SPARQL 1.1 has no timezone conversion, so the compiler renders the local bucket bounds as UTC
instants in a VALUES table (a design choice metric-read leaves open)."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_measure_time import BUYERS, Q2, fixture, outcome

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError


def grouped(metric: str, field: str, grain: str | None = None, **extra: object) -> dict[str, object]:
    entry: dict[str, object] = {"field": field, **({"grain": grain} if grain else {})}
    return {"segments": [BUYERS], "metrics": [metric], "groupBy": [entry], **extra}


@pytest.mark.parametrize(
    ("metric", "field", "grain", "expected", "reported"),
    [
        ("sum_london", "orders.order_ts", None,
         [("2026-02", "20.00"), ("2026-04", "130.00"), ("2026-07", "50.00")], "MONTH"),
        ("sum_utc", "orders.order_ts", "MONTH",
         [("2026-02", "20.00"), ("2026-03", "100.00"), ("2026-04", "30.00"), ("2026-06", "50.00")], "MONTH"),
        ("sum_london", "orders.order_ts", "QUARTER",
         [("2026-Q1", "20.00"), ("2026-Q2", "130.00"), ("2026-Q3", "50.00")], "QUARTER"),
        ("sum_london", "orders.order_ts", "YEAR", [("2026", "200.00")], "YEAR"),
        ("count_date", "orders.order_date", "DAY",
         [("2026-03-31", 1), ("2026-04-01", 1), ("2026-04-10", 1), ("2026-04-15", 1), ("2026-05-01", 1)], "DAY"),
        ("sum_date", "orders.order_date", "MONTH",
         [("2026-03", "100.00"), ("2026-04", "80.00"), ("2026-05", "20.00")], "MONTH"),
    ],
)  # fmt: skip
def test_time_buckets_truncate_in_the_metric_timezone(
    tmp_path: Path, metric: str, field: str, grain: str | None, expected: object, reported: str
) -> None:
    result = execute_measure(*fixture(tmp_path), grouped(metric, field, grain))
    assert (outcome(result), result.get("grain")) == (expected, reported)


def test_offset_less_values_bucket_from_their_stored_zone(tmp_path: Path) -> None:
    result = execute_measure(
        *fixture(tmp_path, "Europe/London"), grouped("sum_local", "orders.order_local_ts", "MONTH")
    )
    # O1 is 31 March 23:30 UTC; O3 (2 May 00:00 London) is 1 May 23:00 UTC
    assert outcome(result) == [("2026-02", "20.00"), ("2026-03", "100.00"), ("2026-04", "50.00"), ("2026-05", "30.00")]


def test_a_time_range_and_a_time_grain_combine(tmp_path: Path) -> None:
    result = execute_measure(*fixture(tmp_path), grouped("sum_london", "orders.order_ts", "MONTH", timeRange=Q2))
    assert outcome(result) == [("2026-04", "130.00")]
    assert result["query"].count('"2026-05"') == 2 and '"2026-07"' not in result["query"]  # buckets within the range


def test_a_fact_without_a_time_value_refuses_incomplete_dimension(tmp_path: Path) -> None:
    result = execute_measure(*fixture(tmp_path, variant="FM"), grouped("sum_london", "orders.order_ts"))
    assert outcome(result)[:3] == ("refused", "execution", "incomplete_dimension")


GRAIN = ("refused", "query_semantics", "grain_mismatch", None)
QD2 = ("refused", "query_semantics", "time_not_queryable", None)


@pytest.mark.parametrize(
    ("stored", "request_", "expected"),
    [
        (None, grouped("sum_london", "orders.order_ts", "DAY"), GRAIN),
        (None, grouped("sum_london", "orders.order_ts", "FORTNIGHT"), GRAIN),
        (None, grouped("sum_london", "region", "MONTH"), GRAIN),
        (None, grouped("sum_as_of", "orders.order_ts", "MONTH"), GRAIN),
        (None, grouped("sum_amount", "orders.order_ts", "MONTH"), QD2),
        (None, grouped("sum_local", "orders.order_local_ts", "MONTH"), QD2),
        (None, grouped("member_count", "orders.order_ts", "MONTH"), QD2),
        (None, {"segments": [BUYERS], "metrics": ["sum_london"], "groupBy": [{"field": "orders.order_ts", "grain": 3}]},
         ("refused", "request_shape", "invalid_shape", None)),
    ],
)  # fmt: skip
def test_unservable_time_groupings_refuse_before_any_execution(
    tmp_path: Path, stored: str | None, request_: dict[str, object], expected: tuple[object, ...]
) -> None:
    assert outcome(execute_measure(*fixture(tmp_path, stored), request_)) == expected


def test_a_day_grain_over_instants_needs_a_bounded_range(tmp_path: Path) -> None:
    metrics, sources, catalog = fixture(tmp_path)
    text = catalog.read_text().replace('"grains": ["MONTH", "QUARTER", "YEAR"]', '"grains": ["DAY", "MONTH"]', 1)
    catalog.write_text(text)
    unbounded = execute_measure(metrics, sources, catalog, grouped("sum_utc", "orders.order_ts", "DAY"))
    assert outcome(unbounded)[:3] == ("refused", "query_semantics", "unsupported_feature")  # 3 years of days
    catalog.write_text(text.replace(', "bucketYears": [2025, 2028]', "", 1))
    undeclared = execute_measure(metrics, sources, catalog, grouped("sum_utc", "orders.order_ts", "MONTH"))
    assert outcome(undeclared)[:3] == ("refused", "query_semantics", "unsupported_feature")  # no range, no window
    april = {"start": "2026-04-01", "end": "2026-05-01"}
    bounded = execute_measure(metrics, sources, catalog, grouped("sum_utc", "orders.order_ts", "DAY", timeRange=april))
    assert outcome(bounded) == [("2026-04-15", "30.00")]


def test_the_guard_binds_the_bucket_table(tmp_path: Path) -> None:
    compiled = compile_measure(*fixture(tmp_path), grouped("sum_london", "orders.order_ts", "MONTH", timeRange=Q2))
    spec, source, query = compiled.spec, compiled.source, compiled.query  # type: ignore[union-attr]
    guard_measure_query(query, spec, source)
    moved = query.replace('"2026-04-30T23:00:00+00:00"', '"2026-05-31T23:00:00+00:00"', 1)
    swapped = (
        query.replace('"2026-04"', '"tmp"', 1).replace('"2026-05"', '"2026-04"', 1).replace('"tmp"', '"2026-05"', 1)
    )
    for text in (moved, swapped):
        assert text != query
        with pytest.raises(AdmissionError) as raised:
            guard_measure_query(text, spec, source)
        assert raised.value.payload.code == "final_query_shape"


def test_another_time_field_buckets_over_its_own_window(tmp_path: Path) -> None:
    """The range bounds the metric's own time; another time field keeps its bucketYears."""
    request = grouped("sum_london", "orders.order_date", "MONTH", timeRange=Q2)
    assert outcome(execute_measure(*fixture(tmp_path), request)) == [("2026-03", "100.00"), ("2026-04", "30.00")]


INVALID_RANGE = ("refused", "query_semantics", "invalid_time_range", None)


@pytest.mark.parametrize(
    ("grain", "time_range"),
    [
        ("MONTH", {"start": "9999-11-01", "end": "9999-12-31"}),  # the December bucket ends on 10000-01-01
        ("WEEK", {"start": "9999-12-20", "end": "9999-12-31"}),  # the last week ends on 10000-01-03
    ],
)
def test_a_bucket_table_past_year_9999_refuses_invalid_time_range(
    tmp_path: Path, grain: str, time_range: dict[str, str]
) -> None:
    metrics, sources, catalog = fixture(tmp_path)
    text = catalog.read_text().replace('"grains": ["MONTH", "QUARTER", "YEAR"]', '"grains": ["WEEK", "MONTH"]', 1)
    catalog.write_text(text)
    request = grouped("sum_london", "orders.order_ts", grain, timeRange=time_range)
    assert outcome(execute_measure(metrics, sources, catalog, request)) == INVALID_RANGE
