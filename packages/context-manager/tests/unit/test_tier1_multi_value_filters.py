# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The filter contract: Cube-idiom filters {dimension, operator, values} on every metric read.

``equals`` with several values is any of them (``IN``), ``notEquals`` none of them (``NOT IN``), and
``gt``/``gte``/``lt``/``lte`` take exactly one value; a list holds 1 to 50 values, each typed by its field.
coa_common.filter_options reads the filter, as the handler does. One value renders the comparison it always
did. The guard admits ``column [NOT] IN (literal, ...)`` with 2 to 50 literals of the column's type, and no
other IN form.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import ComposeRefusal, MetricRead, RefusalReason

from .test_metric_read_dialects import _trino, _typed
from .test_metric_read_sql import CATALOG

pytestmark = pytest.mark.unit

_REGION = "customers.region"


def _amount_filterable(catalog=CATALOG):
    orders = catalog.datasets["orders"]
    amount = dataclasses.replace(orders.fields["amount"], filterable=True)
    fields = {**orders.fields, "amount": amount}
    return dataclasses.replace(
        catalog, datasets={**catalog.datasets, "orders": dataclasses.replace(orders, fields=fields)}
    )


def _request(*filters: dict, **kw) -> dict:
    return {
        "entity": "customer",
        "segments": [{"segment": "buyers"}],
        "metrics": ["sum_amount"],
        "filters": list(filters),
        **kw,
    }


def _cube(operator: str, *values: object, dimension: str = _REGION) -> dict:
    return {"dimension": dimension, "operator": operator, "values": list(values)}


def _sql(request: dict, catalog=CATALOG, dialect: str = "POSTGRESQL") -> str:
    read = bind_metric_request(request, catalog)
    assert isinstance(read, MetricRead), read
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead), compiled
    assert measure_shape_error(compiled.sql, catalog, dialect=dialect) is None, compiled.sql
    return compiled.sql


def _code(request: dict, catalog=CATALOG) -> RefusalReason:
    read = bind_metric_request(request, catalog)
    if isinstance(read, MetricRead):
        read = compile_read(read, catalog)
    assert isinstance(read, ComposeRefusal), read
    return read.reason


# --- binding and compiling ---------------------------------------------------------------


def test_equals_with_several_values_is_any_of_them() -> None:
    assert "j0.region IN ('West', 'East')" in _sql(_request(_cube("equals", "West", "East")))


def test_not_equals_with_several_values_is_none_of_them() -> None:
    assert "j0.region NOT IN ('West', 'East')" in _sql(_request(_cube("notEquals", "West", "East")))


@pytest.mark.parametrize(("operator", "op"), [("equals", "eq"), ("notEquals", "ne"), ("gte", "gte"), ("lt", "lt")])
def test_one_value_compiles_as_the_single_value_filter_did(operator: str, op: str) -> None:
    legacy = {"field": _REGION, "op": op, "value": "West"}
    assert _sql(_request(_cube(operator, "West"))) == _sql(_request(legacy))


@pytest.mark.parametrize(
    "request_",
    [
        {"entity": "customer", "segments": [{"segment": "buyers"}], "read": "count"},
        {"entity": "customer", "segments": [{"segment": "buyers"}], "metrics": ["sum_amount"]},
        {
            "entity": "customer",
            "segments": [{"segment": "buyers"}],
            "metrics": ["sum_amount"],
            "groupBy": [{"field": _REGION}],
        },
    ],
    ids=["count", "sum", "grouped"],
)
def test_every_read_takes_a_multi_value_filter(request_: dict) -> None:
    sql = _sql({**request_, "filters": [_cube("equals", "West", "East")]})
    assert "region IN ('West', 'East')" in sql


def test_numeric_values_are_each_typed_on_trino() -> None:
    catalog = _trino(_amount_filterable())
    sql = _sql(
        _request(_cube("equals", Decimal("30.00"), Decimal("12.5"), dimension="orders.amount")), catalog, "TRINO"
    )
    assert "f.amount IN (CAST('30.00' AS DECIMAL(4, 2)), CAST('12.5' AS DECIMAL(3, 1)))" in sql


@pytest.mark.parametrize(
    ("filter_", "code"),
    [
        (_cube("equals"), RefusalReason.INVALID_SHAPE),
        ({"dimension": _REGION, "operator": "equals", "values": "West"}, RefusalReason.INVALID_SHAPE),
        (_cube("gt", "A", "B"), RefusalReason.INVALID_SHAPE),
        (_cube("equals", *[f"r{i}" for i in range(51)]), RefusalReason.UNSUPPORTED_COMPOSITION),
        (_cube("eq", "West"), RefusalReason.NOT_IN_ENUM),
        (_cube("EQUALS", "West"), RefusalReason.NOT_IN_ENUM),
        ({"dimension": _REGION, "operator": 1, "values": ["West"]}, RefusalReason.INVALID_TYPE),
        ({"dimension": _REGION, "operator": "equals", "values": ["West"], "op": "eq"}, RefusalReason.INVALID_SHAPE),
        (_cube("equals", {"v": "West"}), RefusalReason.INVALID_SHAPE),
        (_cube("equals", "West", 10), RefusalReason.INVALID_TYPE),
    ],
    ids=[
        "empty",
        "not_a_list",
        "gt_two",
        "fifty_one",
        "eq",
        "EQUALS",
        "operator_int",
        "both_forms",
        "object",
        "one_number",
    ],
)
def test_an_unreadable_filter_is_refused_typed(filter_: dict, code: RefusalReason) -> None:
    assert _code(_request(filter_)) is code


def test_fifty_values_are_served() -> None:
    values = [f"r{i}" for i in range(50)]
    assert "j0.region IN (" in _sql(_request(_cube("equals", *values)))


# --- the guard admits [NOT] IN of literals and nothing more ---------------------------------


def _admitted_in() -> str:
    return _sql(_request(_cube("equals", "West", "East")))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("j0.region IN ('West', 'East')", "j0.region IN (SELECT region FROM suite_d_fm.customers)"),
        ("j0.region IN ('West', 'East')", "j0.region IN (j0.region, 'East')"),
        ("j0.region IN ('West', 'East')", "j0.region IN ('West')"),
        ("j0.region IN ('West', 'East')", "j0.region IN (" + ", ".join(f"'r{i}'" for i in range(51)) + ")"),
        ("j0.region IN ('West', 'East')", "x9.region IN ('West', 'East')"),
        ("j0.region IN ('West', 'East')", "j0.region IN ('West', 'East') OR TRUE"),
        ("j0.region IN ('West', 'East')", "j0.region IN (UPPER('West'), 'East')"),
    ],
    ids=["subquery", "column_member", "one_member", "fifty_one", "unbound_alias", "or_true", "function_member"],
)
def test_the_guard_refuses_a_tampered_in_list(old: str, new: str) -> None:
    sql = _admitted_in()
    assert old in sql
    assert measure_shape_error(sql.replace(old, new), CATALOG) is not None


def test_the_guard_refuses_an_untyped_fraction_in_a_trino_in_list() -> None:
    catalog = _trino(_amount_filterable())
    sql = _sql(
        _request(_cube("equals", Decimal("30.00"), Decimal("12.5"), dimension="orders.amount")), catalog, "TRINO"
    )
    tampered = sql.replace("CAST('12.5' AS DECIMAL(3, 1))", "12.5")
    assert tampered != sql and measure_shape_error(tampered, catalog, dialect="TRINO") is not None


# --- No string-to-number coercion of a caller's value, on any engine ------------------


@pytest.mark.parametrize(
    ("filter_", "dialect"),
    [
        (_cube("equals", "30", dimension="orders.amount"), "TRINO"),
        (_cube("equals", Decimal("30"), "12.5", dimension="orders.amount"), "TRINO"),
        ({"field": "orders.amount", "op": "gte", "value": "30"}, "TRINO"),
    ],
    ids=["one_string", "string_among_numbers", "seam_form"],
)
def test_a_string_for_a_numeric_field_is_invalid_type_on_every_engine(filter_: dict, dialect: str) -> None:
    catalog = _trino(_amount_filterable()) if dialect == "TRINO" else _amount_filterable()
    assert _code(_request(filter_), catalog) is RefusalReason.INVALID_TYPE


@pytest.mark.parametrize(
    "filter_",
    [_cube("equals", "30", dimension="orders.amount"), {"field": "orders.amount", "op": "gte", "value": "30"}],
    ids=["cube", "seam_form"],
)
def test_postgresql_already_refuses_the_string(filter_: dict) -> None:
    assert _code(_request(filter_), _amount_filterable()) is RefusalReason.INVALID_TYPE


# Time values on Trino and the guard's IN operator on every engine.


@pytest.mark.parametrize(
    ("dimension", "values", "rendered"),
    [
        (
            "orders.order_date",
            ["2026-04-01", "2026-04-02"],
            "f.order_date IN (CAST('2026-04-01' AS DATE), CAST('2026-04-02' AS DATE))",
        ),
        (
            "orders.placed_local",
            ["2026-04-01T08:30:00", "2026-04-02T08:30:00"],
            "f.placed_local IN (CAST('2026-04-01 08:30:00' AS TIMESTAMP), CAST('2026-04-02 08:30:00' AS TIMESTAMP))",
        ),
    ],
    ids=["date", "dateTime"],
)
def test_several_time_values_are_admitted_on_trino(dimension: str, values: list[str], rendered: str) -> None:
    sql = _sql(_request(_cube("equals", *values, dimension=dimension)), _typed("TRINO"), "TRINO")
    assert rendered in sql


def test_a_date_cast_on_a_datetime_field_is_refused_in_a_trino_list() -> None:
    catalog = _typed("TRINO")
    one = _sql(_request(_cube("equals", "2026-04-01T08:30:00", dimension="orders.placed_local")), catalog, "TRINO")
    bad = one.replace(
        "f.placed_local = CAST('2026-04-01 08:30:00' AS TIMESTAMP)",
        "f.placed_local IN (CAST('2026-04-01' AS DATE), CAST('2026-04-02' AS DATE))",
    )
    assert bad != one and measure_shape_error(bad, catalog, dialect="TRINO") is not None


@pytest.mark.parametrize(
    "new",
    ["j0.secret_col IN ('West', 'East')", "j0.region IN ('West', 1)"],
    ids=["undeclared_column", "mixed_types"],
)
def test_the_postgresql_guard_refuses_an_undeclared_or_mixed_in_list(new: str) -> None:
    sql = _admitted_in()
    assert measure_shape_error(sql.replace("j0.region IN ('West', 'East')", new), CATALOG) is not None


def test_not_in_is_admitted_on_trino() -> None:
    sql = _sql(_request(_cube("notEquals", "West", "East")), _trino(CATALOG), "TRINO")
    assert "j0.region NOT IN ('West', 'East')" in sql


def test_not_equals_with_several_values_on_a_grouped_read() -> None:
    grouped = _request(_cube("notEquals", "West", "East"), groupBy=[{"field": _REGION}])
    assert "j0.region NOT IN ('West', 'East')" in _sql(grouped)


def test_the_value_cap_counts_values_as_submitted() -> None:
    assert "j0.region IN (" in _sql(_request(_cube("equals", *["West"] * 50)))
    assert _code(_request(_cube("equals", *["West"] * 51))) is RefusalReason.UNSUPPORTED_COMPOSITION
