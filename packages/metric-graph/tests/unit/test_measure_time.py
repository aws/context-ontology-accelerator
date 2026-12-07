# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Graph timeRange with the SQL semantics: a half-open fact-grain filter in the metric's timezone,
relative periods, the QD-2 and QD-3 refusals, offset-less values in a declared stored zone,
time declarations at catalog load and the guard's binding of the range."""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from measure_support import (
    LOCAL_TS,
    MEASURES,
    ORDER_DATE,
    ORDER_TS,
    POLICY,
    PRODUCT,
    REGION,
    XSD,
    interest,
    write_fixture,
)

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.measure_time import local_midnight, range_dates
from coa_metric_graph.models import AdmissionError

BUYERS = {"segment": "buyers"}
APRIL = {"start": "2026-04-01", "end": "2026-05-01"}
Q2 = {"start": "2026-04-01", "end": "2026-07-01"}


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"period": "last_quarter"}, "A relative period needs a reference instant with an offset"),
        (
            {"period": "last_quarter", "reference": "2026-05-01"},
            "A relative period needs a reference instant with an offset",
        ),
        ({"period": "unknown", "reference": "2026-05-01T00:00:00Z"}, "The period is not served"),
        (
            {"period": "last_quarter", "basePeriod": "last_year", "reference": "2026-05-01T00:00:00Z"},
            "The period is not served",
        ),
        (
            {"period": "same_period_last_year", "basePeriod": "unknown", "reference": "2026-05-01T00:00:00Z"},
            "The period is not served",
        ),
    ],
)
def test_relative_range_refusal_messages_stay_stable(entry: dict[str, str], message: str) -> None:
    with pytest.raises(AdmissionError) as caught:
        range_dates(entry, ZoneInfo("UTC"))
    assert caught.value.payload.code == "invalid_time_range"
    assert caught.value.payload.message == message


def time_catalog(stored: str | None = None, **changes: object) -> dict[str, object]:
    catalog = copy.deepcopy(MEASURES)
    measures = catalog["measures"]
    assert isinstance(measures, dict)
    sum_amount, count = measures["sum_amount"], measures["order_count"]
    london = {"timeDimension": "orders.order_ts", "timezone": "Europe/London", "timeSemantics": "EVENT"}
    measures["sum_london"] = {**sum_amount, **london, "defaultTimeGrain": "MONTH"}
    measures["sum_utc"] = {**sum_amount, **london, "timezone": "UTC"}
    measures["sum_date"] = {**sum_amount, **london, "timeDimension": "orders.order_date", "timezone": "UTC"}
    measures["count_date"] = {**count, **london, "timeDimension": "orders.order_date", "timezone": "UTC"}
    measures["sum_local"] = {**sum_amount, **london, "timeDimension": "orders.order_local_ts", "timezone": "UTC"}
    measures["sum_as_of"] = {**sum_amount, **london, "timeSemantics": "AS_OF"}
    measures.update(changes)
    years = [2025, 2028]
    local: dict[str, object] = {
        "predicate": LOCAL_TS, "datatype": "dateTime", "grains": ["MONTH"], "localValues": True, "bucketYears": years
    }  # fmt: skip
    if stored is not None:
        local["storedTimezone"] = stored
    catalog["timeFields"] = {
        "orders.order_ts": {
            "predicate": ORDER_TS,
            "datatype": "dateTime",
            "grains": ["MONTH", "QUARTER", "YEAR"],
            "bucketYears": years,
        },
        "orders.order_date": {
            "predicate": ORDER_DATE,
            "datatype": "date",
            "grains": ["DAY", "MONTH"],
            "bucketYears": years,
        },
        "orders.order_local_ts": local,
    }
    catalog["filterable"] = {"product": {"predicate": PRODUCT, "subject": "fact", "datatype": "iri"}}
    return catalog


def fixture(
    tmp_path: Path, stored: str | None = None, variant: str = "TIMES", **changes: object
) -> tuple[Path, Path, Path]:
    times = {item: {"functional": True, "datatypes": [XSD + kind]} for item, kind in
             ((ORDER_TS, "dateTime"), (ORDER_DATE, "date"), (LOCAL_TS, "dateTime"))}  # fmt: skip
    return write_fixture(
        tmp_path,
        variant,
        policy={**POLICY, **times},
        measures=time_catalog(stored, **changes),
        extra_predicates=(ORDER_TS, ORDER_DATE, LOCAL_TS),
    )


def read(metric: str, time_range: object, *segments: dict[str, object], **extra: object) -> dict[str, object]:
    return {"segments": list(segments) or [BUYERS], "metrics": [metric], "timeRange": time_range, **extra}


def outcome(result: dict) -> object:
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"], result.get("pending"))
    return [(g["key"], g["value"]) for g in result["groups"]] if "groups" in result else result["value"]


@pytest.mark.parametrize(
    ("metric", "time_range", "expected"),
    [
        ("sum_london", Q2, "130.00"),  # O1 is 00:30 BST on 1 April; O2 is 00:30 BST on 1 July (excluded)
        ("sum_utc", Q2, "80.00"),  # O1 is 31 March in UTC; O3 and O2 are inside
        ("sum_date", APRIL, "80.00"),  # O2 and O3; O4 on the end date is excluded; O5 has no amount
        ("count_date", APRIL, 3),  # O2, O3 and O5: a fact without the value still counts
        ("sum_london", {"start": "2026-01-01", "end": "2026-03-01"}, "20.00"),
        ("sum_london", {"start": "2027-01-01", "end": "2027-02-01"}, None),
    ],
)
def test_time_range_is_a_half_open_fact_grain_filter_in_the_metric_timezone(
    tmp_path: Path, metric: str, time_range: object, expected: object
) -> None:
    assert outcome(execute_measure(*fixture(tmp_path), read(metric, time_range))) == expected


def test_the_answer_reports_the_resolved_range_in_local_time(tmp_path: Path) -> None:
    result = execute_measure(*fixture(tmp_path), read("sum_london", Q2))
    assert result["resolved_range"] == {"start": "2026-04-01T00:00:00+01:00", "end": "2026-07-01T00:00:00+01:00"}
    assert '"2026-03-31T23:00:00+00:00"' in result["query"] and '"2026-06-30T23:00:00+00:00"' in result["query"]


@pytest.mark.parametrize(
    ("time_range", "expected", "start"),
    [
        ({"period": "last_quarter", "reference": "2026-07-15T12:00:00+01:00"}, "130.00", "2026-04-01T00:00:00+01:00"),
        ({"period": "last_quarter", "reference": "2026-06-30T23:30:00+00:00"}, "130.00", "2026-04-01T00:00:00+01:00"),
        (
            {"period": "same_period_last_year", "basePeriod": "last_quarter", "reference": "2026-07-15T12:00:00+01:00"},
            None,
            "2025-04-01T00:00:00+01:00",
        ),
    ],
)
def test_relative_periods_resolve_to_absolute_local_ranges(
    tmp_path: Path, time_range: dict[str, str], expected: object, start: str
) -> None:
    result = execute_measure(*fixture(tmp_path), read("sum_london", time_range))
    assert (outcome(result), result["resolved_range"]["start"]) == (expected, start)


INVALID = ("refused", "query_semantics", "invalid_time_range", None)


@pytest.mark.parametrize(
    ("metric", "time_range", "expected"),
    [
        ("sum_london", {"start": "2026-13-01", "end": "2026-05-01"}, INVALID),
        ("sum_london", {"start": "2026-05-01", "end": "2026-04-01"}, INVALID),
        ("sum_london", {"start": "2026-04-01"}, INVALID),
        ("sum_london", {"start": "2026-04-01", "end": "2026-05-01", "period": "last_quarter"}, INVALID),
        ("sum_london", {"period": "last_quarter", "reference": "2026-07-15T12:00:00"}, INVALID),
        ("sum_london", {"period": "next_quarter", "reference": "2026-07-15T12:00:00+01:00"}, INVALID),
        (
            "sum_london",
            {"period": "last_quarter", "reference": "2026-07-15T12:00:00+01:00", "calendar": "fiscal"},
            ("refused", "query_semantics", "undeclared_calendar", None),
        ),
        ("sum_amount", APRIL, ("refused", "query_semantics", "time_not_queryable", None)),
        ("sum_local", APRIL, ("refused", "query_semantics", "time_not_queryable", None)),
        ("sum_as_of", APRIL, ("refused", "query_semantics", "unsupported_feature", None)),
        ("member_count", APRIL, ("refused", "query_semantics", "time_not_queryable", None)),
        (
            "sum_london",
            {"start": "2026-04-01", "end": "2026-05-01", "zone": "UTC"},
            ("refused", "request_shape", "undeclared_field", None),
        ),
        ("sum_london", {"start": 20260401, "end": "2026-05-01"}, ("refused", "request_shape", "invalid_shape", None)),
        ("sum_london", ["2026-04-01", "2026-05-01"], ("refused", "request_shape", "invalid_shape", None)),
        ("sum_london", {"period": "last_quarter", "reference": "0001-02-01T00:00:00+00:00"}, INVALID),
    ],
)
def test_malformed_or_unservable_ranges_refuse_before_any_execution(
    tmp_path: Path, metric: str, time_range: object, expected: tuple[object, ...]
) -> None:
    assert outcome(execute_measure(*fixture(tmp_path), read(metric, time_range))) == expected


def test_a_member_count_takes_no_filters(tmp_path: Path) -> None:
    filters = [{"field": "product", "op": "EQ", "value": "https://example.test/fm/id/P1"}]
    request = {"segments": [BUYERS], "metrics": ["member_count"], "filters": filters}
    assert outcome(execute_measure(*fixture(tmp_path), request))[:3] == (
        "refused",
        "query_semantics",
        "unsupported_feature",
    )


def test_a_utc_reference_on_the_last_day_of_a_quarter(tmp_path: Path) -> None:
    time_range = {"period": "last_quarter", "reference": "2026-06-30T23:30:00+00:00"}
    result = execute_measure(*fixture(tmp_path), read("sum_utc", time_range))
    assert (outcome(result), result["resolved_range"]) == (
        "120.00",
        {"start": "2026-01-01T00:00:00+00:00", "end": "2026-04-01T00:00:00+00:00"},
    )  # 30 June in UTC: the last quarter is Q1, with O4 and O1 (31 March 23:30Z)


@pytest.mark.parametrize(("stored", "expected"), [("Europe/London", "50.00"), ("UTC", "150.00")])
def test_offset_less_values_are_read_in_the_declared_stored_zone(tmp_path: Path, stored: str, expected: str) -> None:
    assert outcome(execute_measure(*fixture(tmp_path, stored), read("sum_local", APRIL))) == expected


def test_a_grouped_filtered_time_ranged_read_is_one_statement(tmp_path: Path) -> None:
    filters = [{"field": "product", "op": "EQ", "value": "https://example.test/fm/id/P1"}]
    request = read("sum_london", Q2, groupBy=[{"field": "region"}], filters=filters)
    result = execute_measure(*fixture(tmp_path), request)
    assert outcome(result) == [("East", "30.00"), ("West", "100.00")]
    assert result["query"].count("|| (?ts >=") == 1 and result["query"].count("|| (?t_ts >=") == 1


def test_segments_and_the_range_combine(tmp_path: Path) -> None:
    assert outcome(execute_measure(*fixture(tmp_path), read("sum_london", Q2, interest()))) == "130.00"
    _ = REGION


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"bad": {**MEASURES["measures"]["sum_amount"], "timeDimension": "orders.nosuch", "timezone": "UTC",  # type: ignore[index]
                  "timeSemantics": "EVENT"}}, "no such time dimension"),
        ({"bad": {**MEASURES["measures"]["sum_amount"], "timeDimension": "orders.order_ts",  # type: ignore[index]
                  "timeSemantics": "EVENT"}}, "time semantics without a zone"),
        ({"bad": {**MEASURES["measures"]["sum_amount"], "timeDimension": "orders.order_ts",  # type: ignore[index]
                  "timezone": "Europe/London"}}, "a zone without time semantics"),
        ({"bad": {**MEASURES["measures"]["sum_amount"], "timeDimension": "orders.order_ts",  # type: ignore[index]
                  "timezone": "EST5EDT", "timeSemantics": "EVENT"}}, "the EST5EDT zone, which the catalog refuses"),
    ],
)  # fmt: skip
def test_time_declarations_are_checked_when_the_catalog_loads(
    tmp_path: Path, changes: dict[str, object], message: str
) -> None:
    result = execute_measure(*fixture(tmp_path, **changes), read("sum_london", Q2))
    code = "schema_validation" if message == "no such time dimension" else "bad_definition"
    assert (result["status"], result["stage"], result["code"]) == ("refused", "definition", code), message


def test_local_midnight_in_a_dst_gap_and_overlap() -> None:
    havana = ZoneInfo("America/Havana")
    assert local_midnight(date(2026, 3, 8), havana) == datetime(2026, 3, 8, 5, tzinfo=UTC)
    assert local_midnight(date(2026, 11, 1), havana) == datetime(2026, 11, 1, 4, tzinfo=UTC)


@pytest.mark.parametrize("grouped", [False, True])
def test_the_guard_binds_the_time_range(tmp_path: Path, grouped: bool) -> None:
    extra = {"groupBy": [{"field": "region"}]} if grouped else {}
    compiled = compile_measure(*fixture(tmp_path), read("sum_london", Q2, **extra))
    spec, source, query = compiled.spec, compiled.source, compiled.query  # type: ignore[union-attr]
    shifted = query.replace("2026-06-30T23:00:00+00:00", "2026-07-31T23:00:00+00:00", 1)
    dropped = query.replace("|| (?ts >=", "|| true || (?ts >=", 1)
    for text in (shifted, dropped):
        with pytest.raises(AdmissionError) as raised:
            guard_measure_query(text, spec, source)
        assert raised.value.payload.code == "final_query_shape"
