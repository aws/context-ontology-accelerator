# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A filter's checks run in one order on every layer, so the code never depends on which check ran first.

1. shape (a missing or empty values, a non-list, a nested list): invalid_shape;
2. field (undeclared, or not filterable for the read): undeclared_filter, whatever the value's type, so the code
   never reveals whether a field exists;
3. operator: not_in_enum;
4. value type: invalid_type, with no coercion;
5. allowed values: not_in_enum (field-level allowedValues are not yet projected into tier1).

Today's seam form {field, op, value} follows the same order. Also: the guard's time literals, a dateTimeStamp
list on Trino, and compile_members' refusal of a read with no cohort.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_members, compile_read
from coa_serve.tier1.metric_types import BoundSegment, ComposeRefusal, DatasetField, MetricRead, RefusalReason

from .test_metric_read_dialects import _trino, _typed
from .test_metric_read_sql import CATALOG
from .test_tier1_multi_value_filters import _cube, _request, _sql

pytestmark = pytest.mark.unit

_UNDECLARED, _NOT_FILTERABLE, _REGION = "customers.nosuch", "customers.account_type", "customers.region"


def _code(filter_: dict, catalog=CATALOG) -> RefusalReason:
    read = bind_metric_request(_request(filter_), catalog)
    if isinstance(read, MetricRead):
        read = compile_read(read, catalog)
    assert isinstance(read, ComposeRefusal), read
    return read.reason


def _case(name: str, filter_: dict, code: RefusalReason, red: bool = False):
    return pytest.param(filter_, code, id=name)


_ORDER = [
    # 1. shape first
    _case(
        "empty_values_bad_operator_undeclared",
        {"dimension": _UNDECLARED, "operator": "eq", "values": []},
        RefusalReason.INVALID_SHAPE,
        red=True,
    ),
    _case(
        "non_list_values_undeclared",
        {"dimension": _UNDECLARED, "operator": "equals", "values": "x"},
        RefusalReason.INVALID_SHAPE,
    ),
    _case(
        "nested_list_undeclared",
        {"dimension": _UNDECLARED, "operator": "equals", "values": [["x"]]},
        RefusalReason.INVALID_SHAPE,
    ),
    _case("missing_values", {"dimension": _REGION, "operator": "equals"}, RefusalReason.INVALID_SHAPE),
    # 2. then the field, whatever the operator or the value
    _case(
        "undeclared_bad_operator",
        {"dimension": _UNDECLARED, "operator": "eq", "values": ["x"]},
        RefusalReason.UNDECLARED_FILTER,
        red=True,
    ),
    _case(
        "undeclared_boolean",
        {"dimension": _UNDECLARED, "operator": "equals", "values": [True]},
        RefusalReason.UNDECLARED_FILTER,
        red=True,
    ),
    _case(
        "not_filterable_number",
        {"dimension": _NOT_FILTERABLE, "operator": "equals", "values": [1]},
        RefusalReason.UNDECLARED_FILTER,
    ),
    _case(
        "not_filterable_bad_operator",
        {"dimension": _NOT_FILTERABLE, "operator": "LIKE", "values": ["x"]},
        RefusalReason.UNDECLARED_FILTER,
        red=True,
    ),
    _case(
        "seam_undeclared_bad_op",
        {"field": _UNDECLARED, "op": "LIKE", "value": "x"},
        RefusalReason.UNDECLARED_FILTER,
        red=True,
    ),
    _case(
        "seam_undeclared_boolean", {"field": _UNDECLARED, "op": "EQ", "value": True}, RefusalReason.UNDECLARED_FILTER
    ),
    # 3. then the operator
    _case("declared_bad_operator", {"dimension": _REGION, "operator": "eq", "values": [1]}, RefusalReason.NOT_IN_ENUM),
    _case("seam_declared_bad_op", {"field": _REGION, "op": "LIKE", "value": 1}, RefusalReason.NOT_IN_ENUM, red=True),
    # 4. then the value's type
    _case(
        "declared_wrong_type", {"dimension": _REGION, "operator": "equals", "values": [1]}, RefusalReason.INVALID_TYPE
    ),
    _case(
        "declared_boolean", {"dimension": _REGION, "operator": "equals", "values": [True]}, RefusalReason.INVALID_TYPE
    ),
]


@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
@pytest.mark.parametrize(("filter_", "code"), _ORDER)
def test_a_filter_refusal_follows_the_check_order(filter_: dict, code: RefusalReason, dialect: str) -> None:
    catalog = CATALOG if dialect == "POSTGRESQL" else _trino(CATALOG)
    assert _code(filter_, catalog) is code


# --- the guard's time literals are the compiler's forms only -------------------------------


@pytest.mark.parametrize("bad", ["20260401", "2026-W14-3"], ids=["basic_format", "week_date"])
def test_the_trino_guard_takes_only_extended_iso_dates(bad: str) -> None:
    catalog = _typed("TRINO")
    sql = _sql(_request(_cube("equals", "2026-04-01", "2026-04-02", dimension="orders.order_date")), catalog, "TRINO")
    tampered = sql.replace("CAST('2026-04-01' AS DATE)", f"CAST('{bad}' AS DATE)")
    assert tampered != sql and measure_shape_error(tampered, catalog, dialect="TRINO") is not None


# --- a dateTimeStamp list on Trino ------------------------------------------------------------


def test_a_datetimestamp_list_is_admitted_on_trino() -> None:
    typed = _typed("TRINO")
    orders = typed.datasets["orders"]
    placed_at = DatasetField("placed_at", "dateTimeStamp", filterable=True)
    fields = {**orders.fields, "placed_at": placed_at}
    catalog = dataclasses.replace(
        typed, datasets={**typed.datasets, "orders": dataclasses.replace(orders, fields=fields)}
    )
    values = ["2026-04-01T10:30:00+02:00", "2026-04-02T10:30:00+02:00"]
    sql = _sql(_request(_cube("equals", *values, dimension="orders.placed_at")), catalog, "TRINO")
    assert "AS TIMESTAMP WITH TIME ZONE)" in sql


# --- compile_members refuses a read with no cohort -------------------------------------------


def test_compile_members_refuses_a_read_with_no_cohort() -> None:
    refused = compile_members(MetricRead("customer", "member_count", ()), CATALOG)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_COMPOSITION, refused


def test_compile_members_still_compiles_a_segment_cohort() -> None:
    compiled = compile_members(MetricRead("customer", "member_count", (BoundSegment("buyers"),)), CATALOG)
    assert isinstance(compiled, CompiledRead), compiled


# --- The order runs in steps across all filters; a segment-free read with an undeclared filter ----------


def _codes(*filters: dict, catalog=CATALOG, **kw) -> RefusalReason:
    request = {**_request(*filters), **kw}
    read = bind_metric_request(request, catalog)
    if isinstance(read, MetricRead):
        read = compile_read(read, catalog)
    assert isinstance(read, ComposeRefusal), read
    return read.reason


_BAD_OP = {"dimension": _REGION, "operator": "eq", "values": ["x"]}
_UNDECLARED_X = {"dimension": _UNDECLARED, "operator": "equals", "values": ["x"]}
_ACROSS = [
    pytest.param((_BAD_OP, _UNDECLARED_X), RefusalReason.UNDECLARED_FILTER, id="field_beats_an_earlier_operator"),
    pytest.param(
        ({"dimension": _REGION, "operator": "equals", "values": [1]}, _UNDECLARED_X),
        RefusalReason.UNDECLARED_FILTER,
        id="field_beats_an_earlier_value_type",
    ),
    pytest.param(
        ({"dimension": _REGION, "operator": "equals", "values": [True]}, _BAD_OP),
        RefusalReason.NOT_IN_ENUM,
        id="operator_beats_an_earlier_boolean",
    ),
    pytest.param(
        (
            {"dimension": _UNDECLARED, "operator": "eq", "values": ["x"]},
            {"dimension": _REGION, "operator": "equals", "values": []},
        ),
        RefusalReason.INVALID_SHAPE,
        id="shape_beats_an_earlier_field",
    ),
    pytest.param(
        (
            {"dimension": _REGION, "operator": "equals", "values": ["West", "East"]},
            {"dimension": _NOT_FILTERABLE, "operator": "equals", "values": [1]},
        ),
        RefusalReason.UNDECLARED_FILTER,
        id="a_served_filter_then_a_non_filterable_one",
    ),
]


@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
@pytest.mark.parametrize(("filters", "code"), _ACROSS)
def test_the_check_order_runs_in_steps_across_all_filters(filters: tuple, code: RefusalReason, dialect: str) -> None:
    catalog = CATALOG if dialect == "POSTGRESQL" else _trino(CATALOG)
    assert _codes(*filters, catalog=catalog) is code


def _count(*filters: dict) -> RefusalReason:
    read = bind_metric_request({"entity": "customer", "read": "count", "filters": list(filters)}, CATALOG)
    if isinstance(read, MetricRead):
        read = compile_read(read, CATALOG)
    assert isinstance(read, ComposeRefusal), read
    return read.reason


def test_a_segment_free_count_with_an_undeclared_filter_is_undeclared_filter() -> None:
    assert _count(_UNDECLARED_X) is RefusalReason.UNDECLARED_FILTER


def test_a_segment_free_count_with_a_non_filterable_filter_is_undeclared_filter() -> None:
    assert (
        _count({"dimension": _NOT_FILTERABLE, "operator": "equals", "values": ["x"]}) is RefusalReason.UNDECLARED_FILTER
    )


def test_a_segment_free_count_with_only_a_declared_filter_off_the_entity_stays_unsupported_composition() -> None:
    # orders.product is filterable but is not the customer entity's own dimension
    product = {"dimension": "orders.product", "operator": "equals", "values": ["https://example.test/p"]}
    assert _count(product) is RefusalReason.UNSUPPORTED_COMPOSITION
