# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Time on SQL metric reads: ranges, grains, timezones, DST, as-of.

Witness values are a reference set of time cases: London BST from 2026-03-29,
America/Havana's local-midnight gap on 2026-03-08 and overlap on 2026-11-01 (tzdata 2025b).
"""

from __future__ import annotations

import dataclasses
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import coa_serve.tier1.measure_time as measure_time
import pytest
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.measure_decode import MetricAnswer, decode_rows
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import (
    BoundSegment,
    ComposeRefusal,
    Dataset,
    DatasetField,
    DatasetRelationship,
    MeasureAgg,
    MeasureEntity,
    MetricDefinitionRead,
    MetricRead,
    RefusalReason,
    TimeRange,
)

from .test_metric_read_sql import CATALOG

pytestmark = pytest.mark.unit

_ORDERS = CATALOG.datasets["orders"]


def _time_field(name: str, datatype: str, *grains: str) -> DatasetField:
    """A time dimension whose default grain is its finest (first) grain."""
    return DatasetField(name, datatype, dimension=True, is_time=True, grains=grains, default_grain=grains[0])


_TIME_FIELDS = {
    "order_ts": _time_field("order_ts", "dateTimeStamp", "MONTH", "QUARTER", "YEAR"),
    "order_date": _time_field("order_date", "date", "DAY", "MONTH", "QUARTER", "YEAR"),
    "order_local_ts": _time_field("order_local_ts", "dateTime", "MONTH", "QUARTER", "YEAR"),
}
_BALANCES = Dataset(
    "balances",
    "suite_d_fm.balances",
    ("snapshot_id",),
    {
        "account_id": DatasetField("account_id", "string"),
        "balance": DatasetField("balance", "decimal", scale=2),
        "snapshot_date": _time_field("snapshot_date", "date", "DAY", "MONTH"),
    },
)


def _metric(name: str, field: str, tz: str, **kw) -> MetricDefinitionRead:
    return MetricDefinitionRead(
        name,
        "orders",
        MeasureAgg.SUM,
        "orders.amount",
        time_dimension=field,
        timezone=tz,
        time_semantics="EVENT",
        default_time_grain=kw.pop("grain", "MONTH"),
        **kw,
    )


_METRICS = {
    "sum_amount": _metric("sum_amount", "orders.order_ts", "Europe/London"),
    "sum_amount_utc": _metric("sum_amount_utc", "orders.order_ts", "UTC"),
    "sum_amount_havana": _metric("sum_amount_havana", "orders.order_ts", "America/Havana"),
    "sum_amount_date": _metric("sum_amount_date", "orders.order_date", "UTC", grain="DAY"),
    "sum_amount_local": _metric("sum_amount_local", "orders.order_local_ts", "UTC"),
    "sum_amount_notime": MetricDefinitionRead("sum_amount_notime", "orders", MeasureAgg.SUM, "orders.amount"),
    "sum_balance": MetricDefinitionRead(
        "sum_balance",
        "balances",
        MeasureAgg.SUM,
        "balances.balance",
        time_dimension="balances.snapshot_date",
        timezone="UTC",
        time_semantics="AS_OF",
        default_time_grain="DAY",
    ),
}
TIME_CATALOG = dataclasses.replace(
    CATALOG,
    entities={**CATALOG.entities, "account": MeasureEntity("account", "accounts", "account_id")},
    datasets={
        **CATALOG.datasets,
        "orders": dataclasses.replace(_ORDERS, fields={**_ORDERS.fields, **_TIME_FIELDS}),
        "balances": _BALANCES,
        "accounts": Dataset("accounts", "suite_d_fm.accounts", ("account_id",)),
    },
    relationships=(
        *CATALOG.relationships,
        DatasetRelationship("balances_to_accounts", "balances", "accounts", ("account_id",), ("account_id",)),
    ),
    metrics={**CATALOG.metrics, **_METRICS},
)
_BUYERS = BoundSegment("buyers")


def _with_orders_field(catalog, field: DatasetField):
    orders = catalog.datasets["orders"]
    orders = dataclasses.replace(orders, fields={**orders.fields, field.name: field})
    return dataclasses.replace(catalog, datasets={**catalog.datasets, "orders": orders})


def _with_metric(catalog, metric: MetricDefinitionRead):
    return dataclasses.replace(catalog, metrics={**catalog.metrics, metric.name: metric})


def _local(stored: str | None) -> object:
    return _with_orders_field(TIME_CATALOG, dataclasses.replace(_TIME_FIELDS["order_local_ts"], stored_timezone=stored))


def _compiled(read: MetricRead, catalog=TIME_CATALOG) -> CompiledRead:
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead), compiled
    assert measure_shape_error(compiled.sql, catalog) is None, measure_shape_error(compiled.sql, catalog)
    return compiled


def _refused(read: MetricRead, catalog=TIME_CATALOG) -> RefusalReason:
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, ComposeRefusal), compiled
    return compiled.reason


def _read(metric: str, entity: str = "customer", **kw) -> MetricRead:
    return MetricRead(entity, metric, segments=() if entity == "account" else (_BUYERS,), **kw)


def _range(start: str | None = None, end: str | None = None, **kw) -> TimeRange:
    return TimeRange(start=start, end=end, **kw)


# --- Absolute ranges in the declared timezone, half-open --------------


@pytest.mark.parametrize(
    ("metric", "start", "end", "lower", "upper"),
    [
        ("sum_amount", "2026-04-01", "2026-07-01", "2026-03-31T23:00:00+00:00", "2026-06-30T23:00:00+00:00"),
        ("sum_amount_utc", "2026-04-01", "2026-07-01", "2026-04-01T00:00:00+00:00", "2026-07-01T00:00:00+00:00"),
        # local 00:00 on 2026-03-08 does not exist: the first valid instant is 01:00-04:00 = 05:00Z
        ("sum_amount_havana", "2026-03-08", "2026-03-09", "2026-03-08T05:00:00+00:00", "2026-03-09T04:00:00+00:00"),
        # local 00:00 on 2026-11-01 occurs twice: the earlier is 00:00-04:00 = 04:00Z
        ("sum_amount_havana", "2026-10-31", "2026-11-01", "2026-10-31T04:00:00+00:00", "2026-11-01T04:00:00+00:00"),
    ],
    ids=["london", "utc", "havana-gap", "havana-overlap"],
)
def test_a_range_becomes_utc_instants_on_the_fact_time(
    metric: str, start: str, end: str, lower: str, upper: str
) -> None:
    """London, UTC (the reverse of London) and Havana's gap and overlap boundaries, half-open."""
    sql = _compiled(_read(metric, time_range=_range(start, end))).sql
    assert f"f.order_ts >= CAST('{lower}' AS TIMESTAMPTZ)" in sql
    assert f"f.order_ts < CAST('{upper}' AS TIMESTAMPTZ)" in sql


def test_a_date_field_compares_as_dates() -> None:
    sql = _compiled(_read("sum_amount_date", time_range=_range("2026-04-01", "2026-05-01"))).sql
    assert "f.order_date >= CAST('2026-04-01' AS DATE) AND f.order_date < CAST('2026-05-01' AS DATE)" in sql


@pytest.mark.parametrize(
    "time_range",
    [
        _range("2026-13-01", "2026-05-01"),
        _range("2026-05-01", "2026-04-01"),
        _range("2026-04-01", None),
        _range(None, None, period="next_century", reference="2026-10-19T12:00:00+01:00"),
        _range(None, None, period="last_quarter", reference="2026-10-19T12:00:00"),
    ],
)
def test_malformed_inverted_or_open_ranges_are_refused(time_range: TimeRange) -> None:
    assert _refused(_read("sum_amount", time_range=time_range)) is RefusalReason.INVALID_TIME_RANGE


def test_a_range_on_a_metric_without_a_time_dimension_is_refused() -> None:
    read = _read("sum_amount_notime", time_range=_range("2026-04-01", "2026-05-01"))
    assert _refused(read) is RefusalReason.TIME_NOT_QUERYABLE


# --- Relative periods --------------------------------------------------------


@pytest.mark.parametrize(
    ("metric", "time_range", "resolved"),
    [
        (
            "sum_amount",
            _range(period="last_quarter", reference="2026-10-19T12:00:00+01:00"),
            ("2026-07-01T00:00:00+01:00", "2026-10-01T00:00:00+01:00"),
        ),
        (
            "sum_amount",
            _range(period="same_period_last_year", base_period="last_quarter", reference="2026-10-19T12:00:00+01:00"),
            ("2025-07-01T00:00:00+01:00", "2025-10-01T00:00:00+01:00"),
        ),
        (
            "sum_amount",
            _range(period="last_quarter", reference="2026-09-30T23:30:00+00:00"),
            ("2026-07-01T00:00:00+01:00", "2026-10-01T00:00:00+01:00"),
        ),
        (
            "sum_amount_utc",
            _range(period="last_quarter", reference="2026-09-30T23:30:00+00:00"),
            ("2026-04-01T00:00:00+00:00", "2026-07-01T00:00:00+00:00"),
        ),
        (
            "sum_amount",
            _range(period="last_quarter", reference="2026-03-29T01:30:00+00:00"),
            ("2025-10-01T00:00:00+01:00", "2026-01-01T00:00:00+00:00"),
        ),
    ],
)
def test_relative_periods_resolve_to_reported_local_ranges(
    metric: str, time_range: TimeRange, resolved: tuple[str, str]
) -> None:
    assert _compiled(_read(metric, time_range=time_range)).resolved_range == resolved


def test_an_undeclared_calendar_is_refused() -> None:
    time_range = _range(period="last_quarter", reference="2026-10-19T12:00:00+01:00", calendar="fiscal")
    assert _refused(_read("sum_amount", time_range=time_range)) is RefusalReason.UNDECLARED_CALENDAR


# --- Offset-less values need a stored timezone --------------------------------


def test_offset_less_values_without_a_stored_zone_are_not_queryable_by_time() -> None:
    catalog = _local(None)
    assert _refused(_read("sum_amount_local", time_range=_range("2026-04-01", "2026-05-01")), catalog) is (
        RefusalReason.TIME_NOT_QUERYABLE
    )
    assert _refused(_read("sum_amount_local", group_by="orders.order_local_ts", group_grain="MONTH"), catalog) is (
        RefusalReason.TIME_NOT_QUERYABLE
    )


def test_offset_less_values_are_read_in_their_stored_zone() -> None:
    # 2026-04-01T00:00Z is 01:00 BST: the bound is that London wall time, compared to the stored value as is.
    sql = _compiled(
        _read("sum_amount_local", time_range=_range("2026-04-01", "2026-05-01")), _local("Europe/London")
    ).sql
    assert "f.order_local_ts >= CAST('2026-04-01 01:00:00' AS TIMESTAMP)" in sql
    assert "f.order_local_ts < CAST('2026-05-01 01:00:00' AS TIMESTAMP)" in sql
    assert "AT TIME ZONE" not in sql


# --- The DST rule for stored offset-less values -----------------------
# A stored wall time in an overlap is the earlier instant; one in a gap is the first valid
# instant after it. Engines differ (Postgres reads an overlap time as the later instant), so
# range bounds are computed as stored-zone wall times and compared without a zone conversion.


def _local_metric(stored: str, metric_tz: str) -> object:
    return _with_metric(_local(stored), dataclasses.replace(_METRICS["sum_amount_local"], timezone=metric_tz))


@pytest.mark.parametrize(
    ("instant", "stored", "wall"),
    [
        # Havana falls back 01:00 CDT -> 00:00 CST on 2026-11-01: walls [00:00, 01:00) are first-pass
        # instants 04:00Z..05:00Z, so 05:00Z (inside the second pass) is first reached by wall 01:00.
        ("2026-11-01T05:00:00+00:00", "America/Havana", "2026-11-01T01:00:00"),
        ("2026-11-01T04:00:00+00:00", "America/Havana", "2026-11-01T00:00:00"),
        # London springs forward 01:00 GMT -> 02:00 BST on 2026-03-29: walls in [01:00, 02:00) map to
        # 01:00Z (the gap end), so the bound at 01:00Z starts at the gap start.
        ("2026-03-29T01:00:00+00:00", "Europe/London", "2026-03-29T01:00:00"),
        ("2026-04-01T00:00:00+00:00", "Europe/London", "2026-04-01T01:00:00"),
        ("2026-04-01T00:00:00+00:00", "UTC", "2026-04-01T00:00:00"),
    ],
)
def test_the_wall_bound_is_the_first_stored_wall_time_reaching_the_instant(
    instant: str, stored: str, wall: str
) -> None:
    assert measure_time.wall_bound(datetime.fromisoformat(instant), ZoneInfo(stored)) == datetime.fromisoformat(wall)


def test_a_havana_overlap_value_counts_as_its_earlier_instant() -> None:
    # Chicago's 2026-11-01 midnight is 05:00Z. Havana 00:30 on 2026-11-01 is 04:30Z by that rule
    # (05:30Z by Postgres), so it belongs before that midnight: the upper bound is wall 01:00.
    catalog = _local_metric("America/Havana", "America/Chicago")
    sql = _compiled(_read("sum_amount_local", time_range=_range("2026-10-31", "2026-11-01")), catalog).sql  # type: ignore[arg-type]
    assert "f.order_local_ts >= CAST('2026-10-31 01:00:00' AS TIMESTAMP)" in sql
    assert "f.order_local_ts < CAST('2026-11-01 01:00:00' AS TIMESTAMP)" in sql


@pytest.mark.parametrize(
    ("case_catalog", "case_catalog_2", "expected_text"),
    [
        pytest.param(
            "America/Havana",
            "America/Havana",
            "TO_CHAR(f.order_local_ts, 'YYYY-MM') AS group_key",
            id="offset_less_values_in_the_metric_zone_are_keyed_by_their_wall_time",
        ),
        pytest.param(
            "UTC",
            "Europe/London",
            "TO_CHAR((f.order_local_ts AT TIME ZONE 'UTC') AT TIME ZONE 'Europe/London', 'YYYY-MM')",
            id="offset_less_utc_values_convert_exactly_to_the_metric_zone",
        ),
    ],
)
def test_offset_less(case_catalog, case_catalog_2, expected_text) -> None:
    catalog = _local_metric(case_catalog, case_catalog_2)
    read = _read("sum_amount_local", group_by="orders.order_local_ts", group_grain="MONTH")
    sql = _compiled(read, catalog).sql  # type: ignore[arg-type]
    assert expected_text in sql


def test_offset_less_dst_values_keyed_in_another_zone_are_refused() -> None:
    # The engine's conversion would pick Postgres's instant in an overlap; no key is guessed.
    catalog = _local_metric("Europe/London", "UTC")
    read = _read("sum_amount_local", group_by="orders.order_local_ts", group_grain="MONTH")
    assert _refused(read, catalog) is RefusalReason.UNSUPPORTED_FEATURE  # type: ignore[arg-type]


def test_the_guard_matches_a_bound_literal_to_the_field_type() -> None:
    catalog = _local("Europe/London")
    ok = _UNGROUPED_TIME + "f.order_local_ts >= CAST('2026-04-01 01:00:00' AS TIMESTAMP)"
    assert measure_shape_error(ok, catalog) is None  # type: ignore[arg-type]
    for bad in (
        "f.order_local_ts >= CAST('2026-04-01T00:00:00+00:00' AS TIMESTAMPTZ)",  # session-zone cast
        "f.order_ts >= CAST('2026-04-01 01:00:00' AS TIMESTAMP)",  # an instant field against a wall time
        "f.order_date >= CAST('2026-04-01 01:00:00' AS TIMESTAMP)",
    ):
        assert measure_shape_error(_UNGROUPED_TIME + bad, catalog) is not None, bad  # type: ignore[arg-type]


# --- Grains and truncation in the declared timezone -------------------


@pytest.mark.parametrize(
    "read",
    [
        pytest.param(_read("sum_amount", group_by="orders.order_ts", group_grain="DAY"), id="finer-than-the-field"),
        pytest.param(
            _read("sum_amount", group_by="orders.channel", group_grain="DAY"), id="on-a-field-that-is-not-time"
        ),
        pytest.param(
            _read(
                "sum_balance",
                entity="account",
                group_by="balances.snapshot_date",
                group_grain="MONTH",
                time_range=_range("2026-04-01", "2026-07-01"),
            ),
            id="an-as-of-metric-grouped-by-its-own-time",
        ),
    ],
)
def test_a_grain_the_field_or_metric_does_not_allow_is_refused(read: MetricRead) -> None:
    assert _refused(read) is RefusalReason.GRAIN_MISMATCH


def test_an_omitted_grain_uses_the_metric_default_and_truncates_in_its_timezone() -> None:
    compiled = _compiled(_read("sum_amount", group_by="orders.order_ts"))
    assert compiled.grain == "MONTH"
    assert "GROUP BY GROUPING SETS ((TO_CHAR(f.order_ts AT TIME ZONE 'Europe/London', 'YYYY-MM')), ())" in compiled.sql


def test_utc_truncation_differs_from_london() -> None:
    compiled = _compiled(_read("sum_amount_utc", group_by="orders.order_ts", group_grain="MONTH"))
    assert "TO_CHAR(f.order_ts AT TIME ZONE 'UTC', 'YYYY-MM') AS group_key" in compiled.sql


# --- As-of metrics at one as-of point -----------------------------------------


def test_an_as_of_range_reads_the_latest_snapshot_before_the_range_end() -> None:
    compiled = _compiled(_read("sum_balance", entity="account", time_range=_range("2026-04-01", "2026-07-01")))
    assert compiled.as_of
    assert compiled.sql.startswith("SELECT f.snapshot_date AS as_of, SUM(f.balance) AS sum_value")
    assert compiled.sql.endswith("GROUP BY f.snapshot_date\nORDER BY as_of DESC NULLS LAST\nLIMIT 1")
    rows = [{"as_of": "2026-06-30", "sum_value": Decimal("170.00"), "value_count": 2, "row_count": 2, "fact_count": 2}]
    assert decode_rows(compiled, rows) == MetricAnswer(value=Decimal("170.00"))
    assert decode_rows(compiled, []) == MetricAnswer(value=None)


# --- binding -------------------------------------------------------------------------


def test_time_range_and_grain_bind_from_the_structured_call() -> None:
    request = {
        "entity": "customer",
        "segments": [{"segment": "buyers"}],
        "metrics": ["sum_amount"],
        "groupBy": [{"field": "orders.order_ts", "grain": "MONTH"}],
        "timeRange": {"period": "last_quarter", "reference": "2026-10-19T12:00:00+01:00"},
    }
    read = bind_metric_request(request, TIME_CATALOG)
    assert isinstance(read, MetricRead), read
    assert read.group_grain == "MONTH"
    assert read.time_range == TimeRange(period="last_quarter", reference="2026-10-19T12:00:00+01:00")


def test_an_unknown_time_range_key_is_undeclared() -> None:
    request = {
        "entity": "customer",
        "metrics": ["sum_amount"],
        "timeRange": {"start": "2026-04-01", "end": "2026-05-01", "tz": "UTC"},
    }
    refused = bind_metric_request(request, TIME_CATALOG)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNDECLARED_FIELD


# --- AS_OF boundaries and correlated lookup shapes ------------------------------------


def test_an_as_of_read_never_picks_a_snapshot_without_a_date() -> None:
    compiled = _compiled(_read("sum_balance", entity="account"))
    assert compiled.sql.endswith("ORDER BY as_of DESC NULLS LAST\nLIMIT 1")
    nulls_first = compiled.sql.replace("DESC NULLS LAST", "DESC")
    assert measure_shape_error(nulls_first, TIME_CATALOG) is not None
    undated = [{"as_of": None, "sum_value": Decimal("10.00"), "value_count": 1, "row_count": 1, "fact_count": 1}]
    assert decode_rows(compiled, undated) == MetricAnswer(value=None)


@pytest.mark.parametrize(
    "extra", [", ROLLUP (f.snapshot_date)", ", CUBE (f.snapshot_date)", ", f.account_id", " WITH TOTALS"]
)
def test_an_as_of_read_groups_by_its_snapshot_time_and_nothing_else(extra: str) -> None:
    sql = _compiled(_read("sum_balance", entity="account")).sql
    assert "\nGROUP BY f.snapshot_date\n" in sql
    widened = sql.replace("GROUP BY f.snapshot_date", f"GROUP BY f.snapshot_date{extra}")
    assert measure_shape_error(widened, TIME_CATALOG) == "an as-of read groups by its snapshot time only"


def test_the_as_of_point_is_the_latest_snapshot_before_the_range_end() -> None:
    # "the latest snapshot date before the range end"; the range start does not bound it.
    sql = _compiled(_read("sum_balance", entity="account", time_range=_range("2026-05-01", "2026-06-01"))).sql
    assert "f.snapshot_date < CAST('2026-06-01' AS DATE)" in sql
    assert ">=" not in sql


def test_timestamped_snapshots_are_grouped_by_their_local_date() -> None:
    stamped = dataclasses.replace(_BALANCES.fields["snapshot_date"], datatype="dateTimeStamp")
    balances = dataclasses.replace(_BALANCES, fields={**_BALANCES.fields, "snapshot_date": stamped})
    catalog = dataclasses.replace(TIME_CATALOG, datasets={**TIME_CATALOG.datasets, "balances": balances})
    sql = _compiled(_read("sum_balance", entity="account"), catalog).sql
    assert sql.startswith("SELECT TO_CHAR(f.snapshot_date AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS as_of,")


def test_an_as_of_avg_keeps_its_declared_scale() -> None:
    avg = dataclasses.replace(_METRICS["sum_balance"], name="avg_balance", agg=MeasureAgg.AVG, scale=2)
    catalog = _with_metric(TIME_CATALOG, avg)
    assert _compiled(_read("avg_balance", entity="account"), catalog).scale == 2


# --- Time-window bounds and grouped query shapes --------------------------------------


@pytest.mark.parametrize(
    "time_range",
    [
        _range("0001-01-01", "0001-01-02"),
        _range(period="last_quarter", reference="0001-02-01T00:00:00+00:00"),
        _range(period="same_period_last_year", base_period="last_quarter", reference="0001-05-01T00:00:00+00:00"),
        _range("2020-01-01", "2020-02-01", period="last_quarter", reference="2026-10-19T12:00:00+01:00"),
        _range("2026-04-01", "2026-05-01", reference="garbage"),
        _range(period="last_quarter", base_period="last_year", reference="2026-10-19T12:00:00+01:00"),
    ],
)
def test_out_of_range_or_contradictory_ranges_refuse_invalid_time_range(time_range: TimeRange) -> None:
    catalog = _with_metric(TIME_CATALOG, dataclasses.replace(_METRICS["sum_amount"], timezone="Asia/Tokyo"))
    assert _refused(_read("sum_amount", time_range=time_range), catalog) is RefusalReason.INVALID_TIME_RANGE


@pytest.mark.parametrize("name", ["CET", "EST", "MET", "WET", "EST5EDT"])
def test_zone_names_postgres_reads_as_fixed_abbreviations_are_refused(name: str) -> None:
    catalog = _with_metric(TIME_CATALOG, dataclasses.replace(_METRICS["sum_amount"], timezone=name))
    read = _read("sum_amount", time_range=_range("2026-07-02", "2026-07-03"))
    assert _refused(read, catalog) is RefusalReason.BAD_DEFINITION


@pytest.mark.parametrize("name", ["posix/Europe/London", "right/Europe/London", "posix/UTC", "right/UTC"])
def test_host_timezone_trees_are_not_metric_timezones(name: str) -> None:
    assert measure_time.zone(name) is None
    catalog = _with_metric(TIME_CATALOG, dataclasses.replace(_METRICS["sum_amount"], timezone=name))
    read = _read("sum_amount", time_range=_range("2026-07-02", "2026-07-03"))
    assert _refused(read, catalog) is RefusalReason.BAD_DEFINITION


@pytest.mark.parametrize(
    ("entry", "detail"),
    [
        (_range(period="last_quarter"), "a relative period needs a reference instant with an offset"),
        (
            _range(period="last_quarter", reference="2026-05-01"),
            "a relative period needs a reference instant with an offset",
        ),
        (_range(period="unknown", reference="2026-05-01T00:00:00Z"), "period 'unknown' is not served"),
        (
            _range(period="last_quarter", base_period="last_year", reference="2026-05-01T00:00:00Z"),
            "basePeriod applies to same_period_last_year only",
        ),
        (
            _range(period="same_period_last_year", base_period="unknown", reference="2026-05-01T00:00:00Z"),
            "period 'same_period_last_year' is not served",
        ),
    ],
)
def test_relative_range_refusal_details_stay_stable(entry: TimeRange, detail: str) -> None:
    result = measure_time.resolve(entry, ZoneInfo("UTC"))
    assert isinstance(result, ComposeRefusal)
    assert result.reason is RefusalReason.INVALID_TIME_RANGE
    assert result.detail == detail


def test_a_field_with_no_grain_list_allows_its_default_grain() -> None:
    catalog = _with_orders_field(TIME_CATALOG, dataclasses.replace(_TIME_FIELDS["order_ts"], grains=()))
    assert _compiled(_read("sum_amount", group_by="orders.order_ts"), catalog).grain == "MONTH"


_UNGROUPED_TIME = (
    "SELECT SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
    " COUNT(DISTINCT f.order_id) AS fact_count FROM suite_d_fm.orders f WHERE "
)


@pytest.mark.parametrize(
    "sql",
    [
        _UNGROUPED_TIME + "(f.channel AT TIME ZONE 'UTC') >= CAST('2026-01-01' AS DATE)",
        _UNGROUPED_TIME + "(f.order_ts AT TIME ZONE 5) >= CAST('2026-01-01' AS TIMESTAMPTZ)",
        _UNGROUPED_TIME + "f.order_ts >= CAST('now' AS TIMESTAMPTZ)",
        _UNGROUPED_TIME + "f.channel >= CAST('2026-01-01' AS DATE)",
    ],
)
def test_the_guard_admits_time_bounds_only_on_time_fields_with_fixed_values(sql: str) -> None:
    assert measure_shape_error(sql, TIME_CATALOG) is not None
