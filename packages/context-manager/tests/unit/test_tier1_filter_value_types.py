# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A caller's filter value has its field's type in tier1, on every engine, before any engine.

A boolean field takes only JSON true and false (no coercion, as). A date or timestamp value that
does not parse is invalid_type. The guard refuses an IN list whose literals are not of the column's kind on
every engine, and a negated string literal anywhere. compile_read's members path compiles only a
member-count read.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import BoundSegment, ComposeRefusal, MetricRead, Op, QueryFilter, RefusalReason

from .test_metric_read_dialects import _filtered, _trino, _typed
from .test_metric_read_sql import CATALOG
from .test_tier1_multi_value_filters import _admitted_in, _amount_filterable, _cube, _request, _sql

pytestmark = pytest.mark.unit
_ENGINES = ["POSTGRESQL", "TRINO"]


def _compiled(query_filter: QueryFilter, dialect: str) -> CompiledRead | ComposeRefusal:
    return compile_read(_filtered(query_filter), _typed(dialect))


def _code(query_filter: QueryFilter, dialect: str) -> RefusalReason:
    refused = _compiled(query_filter, dialect)
    assert isinstance(refused, ComposeRefusal), refused
    return refused.reason


# --- booleans ----------------------------------------------------------------------------


@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
def test_a_json_boolean_filters_a_boolean_field(dialect: str) -> None:
    compiled = _compiled(QueryFilter("orders.is_gift", Op.EQ, (True,)), dialect)
    assert isinstance(compiled, CompiledRead) and "f.is_gift = TRUE" in compiled.sql, compiled
    assert measure_shape_error(compiled.sql, _typed(dialect), dialect=dialect) is None


@pytest.mark.parametrize(
    ("dialect", "value"),
    [(dialect, value) for dialect in _ENGINES for value in ("true", "false", "TRUE", "1")],
)
def test_a_string_is_never_a_boolean(dialect: str, value: str) -> None:
    assert _code(QueryFilter("orders.is_gift", Op.EQ, (value,)), dialect) is RefusalReason.INVALID_TYPE


@pytest.mark.parametrize("dialect", _ENGINES)
@pytest.mark.parametrize("field", ["customers.region", "orders.qty", "orders.order_date"])
def test_a_boolean_on_another_field_is_invalid_type(dialect: str, field: str) -> None:
    assert _code(QueryFilter(field, Op.EQ, (True,)), dialect) is RefusalReason.INVALID_TYPE


def test_todays_seam_form_takes_a_json_boolean() -> None:
    catalog = _typed("POSTGRESQL")
    request = {
        "entity": "customer",
        "segments": [{"segment": "buyers"}],
        "metrics": ["sum_amount"],
        "filters": [{"field": "orders.is_gift", "op": "eq", "value": True}],
    }
    read = bind_metric_request(request, catalog)
    assert isinstance(read, MetricRead), read
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead) and "f.is_gift = TRUE" in compiled.sql, compiled


# --- dates and timestamps are checked in tier1 -------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("orders.order_date", "garbage"),
        ("orders.order_date", "2026-02-30"),
        ("orders.order_date", "2026-04-01T00:00:00"),
        ("orders.placed_local", "garbage"),
        ("orders.placed_local", "2026-04-01T08:30:00+02:00"),  # an offset only on a dateTimeStamp
    ],
    ids=["date_garbage", "date_no_such_day", "date_with_time", "datetime_garbage", "datetime_with_offset"],
)
def test_postgresql_refuses_a_time_value_that_does_not_parse(field: str, value: str) -> None:
    assert _code(QueryFilter(field, Op.GTE, (value,)), "POSTGRESQL") is RefusalReason.INVALID_TYPE


@pytest.mark.parametrize(
    ("field", "value", "term"),
    [
        ("orders.order_date", "2026-04-01", "f.order_date >= '2026-04-01'"),
        ("orders.placed_local", "2026-04-01T08:30:00", "f.placed_local >= '2026-04-01T08:30:00'"),
    ],
)
def test_postgresql_keeps_the_text_of_a_valid_time_value(field: str, value: str, term: str) -> None:
    compiled = _compiled(QueryFilter(field, Op.GTE, (value,)), "POSTGRESQL")
    assert isinstance(compiled, CompiledRead) and term in compiled.sql, compiled


# --- the guard ---------------------------------------------------------------------


def _numeric_in() -> str:
    return _sql(
        _request(_cube("notEquals", Decimal("3.00"), Decimal("12.5"), dimension="orders.amount")), _amount_filterable()
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("f.amount NOT IN (3.00, 12.5)", "f.amount NOT IN ('3', '12.5')"),
        ("f.amount NOT IN (3.00, 12.5)", "f.amount NOT IN (3.00, '12.5')"),  # mixed kinds, refused since 50d96a8
    ],
    ids=["strings_in_a_numeric_list", "one_string_in_a_numeric_list"],
)
def test_the_postgresql_guard_refuses_strings_in_a_numeric_list(old: str, new: str) -> None:
    sql = _numeric_in()
    assert old in sql
    assert measure_shape_error(sql.replace(old, new), _amount_filterable()) is not None


def test_the_postgresql_guard_refuses_numbers_in_a_string_list() -> None:
    sql = _admitted_in()
    assert measure_shape_error(sql.replace("j0.region IN ('West', 'East')", "j0.region IN (1, 2)"), CATALOG) is not None


@pytest.mark.parametrize(
    ("dialect", "new"),
    [(d, n) for d in _ENGINES for n in ("j0.region IN (-'West', 'East')", "j0.region = -'West'")],
)
def test_the_guard_refuses_a_negated_string(dialect: str, new: str) -> None:
    sql = _admitted_in()
    catalog = CATALOG if dialect == "POSTGRESQL" else _trino(CATALOG)
    if dialect == "TRINO":
        sql = _sql(_request(_cube("equals", "West", "East")), catalog, "TRINO")
    assert measure_shape_error(sql.replace("j0.region IN ('West', 'East')", new), catalog, dialect=dialect) is not None


# --- compile_read's members path compiles only a member-count read --------------------------------------


def test_the_members_path_compiles_only_a_member_count_read() -> None:
    read = MetricRead("customer", "sum_amount", (BoundSegment("buyers"),))
    refused = compile_read(read, CATALOG, members=True)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE, refused


# --- pinned --------------


def _numeric_list() -> str:
    return _sql(
        _request(_cube("notEquals", Decimal("3.00"), Decimal("12"), dimension="orders.amount")), _amount_filterable()
    )


@pytest.mark.parametrize(
    "new",
    ["f.amount NOT IN ('3', '12')", "f.amount NOT IN (TRUE, 12)", "f.amount NOT IN (-'3', -'12')"],
    ids=["strings", "boolean_and_number", "negated_strings"],
)
def test_the_postgresql_guard_refuses_a_numeric_list_of_other_kinds(new: str) -> None:
    sql = _numeric_list()
    assert "f.amount NOT IN (3.00, 12)" in sql
    assert measure_shape_error(sql.replace("f.amount NOT IN (3.00, 12)", new), _amount_filterable()) is not None


@pytest.mark.parametrize("new", ["j0.region IN (1, 2)", "j0.region IN (TRUE, FALSE)"], ids=["numbers", "booleans"])
def test_the_postgresql_guard_refuses_a_string_list_of_other_kinds(new: str) -> None:
    sql = _admitted_in()
    assert measure_shape_error(sql.replace("j0.region IN ('West', 'East')", new), CATALOG) is not None


def test_a_bad_date_in_a_postgresql_list_is_invalid_type() -> None:
    filter_ = QueryFilter("orders.order_date", Op.EQ, ("garbage", "2026-01-01"))
    assert _code(filter_, "POSTGRESQL") is RefusalReason.INVALID_TYPE
