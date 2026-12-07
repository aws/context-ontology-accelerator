# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Trino-dialect SQL types every fractional number as DECIMAL(p, s), never a bare literal.

Athena engine v3 reads an untyped decimal literal as DOUBLE, so ``score >= 0.8000000000000000001``
compared in floating point admits a score of exactly 0.8 (a reference case: 180.00 instead of 150.00).
Local Trino 484 reads it as a decimal and cannot show the defect, so the guard here is the text:
the measure path and the members/count composer render ``CAST('<digits>' AS DECIMAL(p, s))`` with
the value's own precision and scale. Integers stay bare unless they exceed BIGINT. PostgreSQL measure
text is unchanged.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest
import sqlglot
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import (
    BoundSegment,
    ComposeOk,
    ComposeRefusal,
    Condition,
    MeasureCatalog,
    MetricRead,
    Op,
    QueryFilter,
    RefusalReason,
    ResolvedCall,
)
from sqlglot import exp

from .test_composer import _SPACE, _affinity_to
from .test_metric_read_dialects import _trino, _typed
from .test_metric_read_sql import CATALOG, JAZZ

pytestmark = pytest.mark.unit

_EXACT = Decimal("0.8000000000000000001")
_TYPED_EXACT = "CAST('0.8000000000000000001' AS DECIMAL(19, 19))"


def _jazz(threshold: object) -> BoundSegment:
    return BoundSegment("interested_in", {"topic": JAZZ, "threshold": threshold, "evidence": "observed"})


def _jazz_call(threshold: object) -> ResolvedCall:
    return ResolvedCall(
        space=_SPACE, conditions=(Condition(metric=_affinity_to(), params={"topic": "jazz", "threshold": threshold}),)
    )


def _filterable_amount() -> MeasureCatalog:
    """The Trino typed catalog with orders.amount (decimal, scale 2) filterable."""
    catalog = _typed("TRINO")
    orders = catalog.datasets["orders"]
    amount = dataclasses.replace(orders.fields["amount"], filterable=True)
    orders = dataclasses.replace(orders, fields={**orders.fields, "amount": amount})
    return dataclasses.replace(catalog, datasets={**catalog.datasets, "orders": orders})


def _compiled(read: MetricRead, catalog) -> CompiledRead:
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead), compiled
    return compiled


def _bare_fractions(sql: str) -> list[str]:
    """Numeric literals with a fractional part that are not the operand of a CAST."""
    tree = sqlglot.parse_one(sql, read="trino")
    return [
        lit.sql()
        for lit in tree.find_all(exp.Literal)
        if not lit.is_string and "." in lit.this and not isinstance(lit.parent, exp.Cast)
    ]


def test_a_trino_segment_threshold_is_a_typed_decimal() -> None:
    sql = _compiled(MetricRead("customer", "sum_amount", (_jazz(_EXACT),)), _trino(CATALOG)).sql
    assert f"s0.score >= {_TYPED_EXACT}" in sql
    assert measure_shape_error(sql, _trino(CATALOG), dialect="TRINO") is None


@pytest.mark.parametrize(
    ("value", "typed"),
    [
        (Decimal("0.5"), "CAST('0.5' AS DECIMAL(1, 1))"),
        (Decimal("12.50"), "CAST('12.50' AS DECIMAL(4, 2))"),
        (Decimal("-0.25"), "CAST('-0.25' AS DECIMAL(2, 2))"),
        (Decimal("12345678901234567.89"), "CAST('12345678901234567.89' AS DECIMAL(19, 2))"),
        (10**20, "CAST('100000000000000000000' AS DECIMAL(21, 0))"),
    ],
)
def test_a_trino_query_filter_number_is_a_typed_decimal(value: object, typed: str) -> None:
    read = MetricRead(
        "customer", "sum_amount", (BoundSegment("buyers"),), filters=(QueryFilter("orders.amount", Op.GT, (value,)),)
    )
    sql = _compiled(read, _filterable_amount()).sql
    assert f"f.amount > {typed}" in sql
    assert measure_shape_error(sql, _filterable_amount(), dialect="TRINO") is None


def test_a_trino_integer_within_bigint_stays_bare() -> None:
    read = MetricRead(
        "customer", "sum_amount", (BoundSegment("buyers"),), filters=(QueryFilter("orders.qty", Op.EQ, (2,)),)
    )
    assert "f.qty = 2" in _compiled(read, _typed("TRINO")).sql


def test_postgresql_measure_text_keeps_bare_decimals() -> None:
    sql = _compiled(MetricRead("customer", "sum_amount", (_jazz(_EXACT),)), CATALOG).sql
    assert "s0.score >= 0.8000000000000000001" in sql and "CAST(" not in sql


@pytest.mark.parametrize("threshold", [_EXACT, Decimal("0.5"), "0.8000000000000000001"])
@pytest.mark.parametrize("group_by", [None, "customers.region"])
def test_no_bare_fractional_literal_reaches_trino_measure_sql(threshold: object, group_by: str | None) -> None:
    read = MetricRead("customer", "avg_amount", (_jazz(threshold),), group_by=group_by)
    assert _bare_fractions(_compiled(read, _trino(CATALOG)).sql) == []


def test_the_composer_types_a_fractional_threshold() -> None:
    composed = compose(_jazz_call(_EXACT))
    assert isinstance(composed, ComposeOk), composed
    assert f"a_0.score > {_TYPED_EXACT}" in composed.sql
    assert _bare_fractions(composed.sql) == []


def test_the_typed_threshold_stays_exact_when_transpiled_for_postgres() -> None:
    composed = compose(_jazz_call(_EXACT))
    assert isinstance(composed, ComposeOk), composed
    assert (
        "CAST('0.8000000000000000001' AS DECIMAL(19, 19))"
        in sqlglot.transpile(composed.sql, read="trino", write="postgres")[0]
    )


def test_the_guard_refuses_a_cast_that_rounds_its_digits() -> None:
    catalog = _trino(CATALOG)
    sql = _compiled(MetricRead("customer", "sum_amount", (_jazz(Decimal("0.5")),)), catalog).sql
    for bare in ("0.5", "CAST('0.5' AS DECIMAL(1, 1))"):
        if f"s0.score >= {bare}" in sql:
            rounded = sql.replace(f"s0.score >= {bare}", "s0.score >= CAST('0.8000000000000000001' AS DECIMAL(2, 1))")
            assert measure_shape_error(rounded, catalog, dialect="TRINO") is not None
            return
    raise AssertionError(sql)


# --- F5-2 / F5-3: no DECIMAL beyond 38 digits ------------------------------------

_THIRTY_NINE = [Decimal("0." + "1" * 39), Decimal("-0." + "1" * 39), Decimal("1" * 20 + "." + "1" * 19)]


@pytest.mark.parametrize("value", _THIRTY_NINE, ids=["fraction", "negative_fraction", "mixed"])
def test_a_trino_filter_number_of_39_digits_is_refused(value: Decimal) -> None:
    read = MetricRead(
        "customer", "sum_amount", (BoundSegment("buyers"),), filters=(QueryFilter("orders.amount", Op.GT, (value,)),)
    )
    refused = compile_read(read, _filterable_amount())
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_KIND, refused


def test_the_composer_refuses_a_number_of_39_digits() -> None:
    refused = compose(_jazz_call(_THIRTY_NINE[0]))  # within the threshold's bounds 0..1
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_KIND, refused


@pytest.mark.parametrize("value", [Decimal("0." + "1" * 38), Decimal("1" * 19 + "." + "1" * 19)])
def test_38_digits_still_render_typed(value: Decimal) -> None:
    read = MetricRead(
        "customer", "sum_amount", (BoundSegment("buyers"),), filters=(QueryFilter("orders.amount", Op.GT, (value,)),)
    )
    assert "AS DECIMAL(38, " in _compiled(read, _filterable_amount()).sql


# --- F5-4: the production guard refuses an untyped fraction on Trino ------------


@pytest.mark.parametrize("bare", ["0.5", "5E-1", "-0.5"])
def test_the_trino_guard_refuses_an_untyped_fractional_literal(bare: str) -> None:
    catalog = _trino(CATALOG)
    sql = _compiled(MetricRead("customer", "sum_amount", (_jazz(Decimal("0.5")),)), catalog).sql
    assert "CAST('0.5' AS DECIMAL(1, 1))" in sql
    error = measure_shape_error(sql.replace("CAST('0.5' AS DECIMAL(1, 1))", bare), catalog, dialect="TRINO")
    assert error is not None and "DOUBLE" in error, error


def test_the_guard_keeps_typed_fractions_and_bare_integers_on_trino_and_bare_decimals_on_postgresql() -> None:
    catalog = _trino(CATALOG)
    sql = _compiled(MetricRead("customer", "sum_amount", (_jazz(Decimal("0.5")),)), catalog).sql
    assert measure_shape_error(sql, catalog, dialect="TRINO") is None
    read = MetricRead(
        "customer", "sum_amount", (BoundSegment("buyers"),), filters=(QueryFilter("orders.qty", Op.EQ, (2,)),)
    )
    assert measure_shape_error(_compiled(read, _typed("TRINO")).sql, _typed("TRINO"), dialect="TRINO") is None
    postgres = _compiled(MetricRead("customer", "sum_amount", (_jazz(Decimal("0.5")),)), CATALOG).sql
    assert "s0.score >= 0.5" in postgres and measure_shape_error(postgres, CATALOG) is None
