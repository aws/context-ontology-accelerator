# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A number with more digits than any DECIMAL holds is refused, typed and at once, on every dialect.

A filter value or a NUMBER parameter such as ``1E+4400`` is a finite decimal, so it passes validation. Expanded to a
whole integer it broke Python's 4300-digit conversion limit (a ValueError, so the call errored instead of refusing),
and ``1E+1000000`` spent about a minute of CPU before the digit limit refused it. The digit count is now read from
the number as written, before anything expands it.
"""

from __future__ import annotations

import time
from decimal import Decimal

import pytest
from coa_serve.tier1.composer.sql.composer import _coerce_number, exact_literal, validate_value
from coa_serve.tier1.measure_dialect import POSTGRESQL, TRINO, _number_literal
from coa_serve.tier1.metric_types import ComposeRefusal, MetricParameter, Op, ParamType, QueryFilter, RefusalReason

from .test_tier1_filter_value_types import _compiled

pytestmark = pytest.mark.unit

HUGE = [Decimal("1E+4400"), Decimal("-1E+4400"), Decimal("1E+1000000"), 10**4400]


@pytest.mark.parametrize("value", HUGE, ids=["1e4400", "-1e4400", "1e1000000", "int-10**4400"])
def test_a_number_too_long_for_any_decimal_is_refused_at_once(value: object) -> None:
    started = time.process_time()
    refused = exact_literal(value)
    assert time.process_time() - started < 0.5
    assert isinstance(refused, ComposeRefusal) and refused.reason == RefusalReason.UNSUPPORTED_KIND


@pytest.mark.parametrize("dialect", [POSTGRESQL, TRINO], ids=["postgresql", "trino"])
@pytest.mark.parametrize("token", ["1E+4400", "1E+1000000"])
def test_a_filter_number_too_long_is_refused_on_every_dialect(dialect: object, token: str) -> None:
    started = time.process_time()
    refused = _number_literal(_coerce_number(token), dialect)
    assert time.process_time() - started < 0.5
    assert isinstance(refused, ComposeRefusal) and refused.reason == RefusalReason.UNSUPPORTED_KIND


@pytest.mark.parametrize(
    ("value", "rendered"),
    [(Decimal("1E+2"), "100"), (10**18, "1" + "0" * 18), (Decimal("0.8"), "CAST('0.8' AS DECIMAL(1, 1))")],
)
def test_numbers_that_fit_render_as_before(value: object, rendered: str) -> None:
    assert exact_literal(_coerce_number(str(value)) if isinstance(value, Decimal) else value) == rendered


# A caller's wire filter, ``{"field": "orders.qty", "op": "gt", "value": 1E+1000000}``, reaches the SQL through the
# filter path, not the composer's parameters. 1E-1000000 has as many digits after the point when written out.
WIRE = [Decimal("1E+4400"), Decimal("1E+1000000"), Decimal("-1E+1000000"), Decimal("1E-1000000"), 10**4400]
WIRE_IDS = ["1e4400", "1e1000000", "-1e1000000", "1e-1000000", "int-10**4400"]


@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
@pytest.mark.parametrize("value", WIRE, ids=WIRE_IDS)
def test_a_wire_filter_number_too_long_for_any_decimal_is_refused_at_once(dialect: str, value: object) -> None:
    started = time.process_time()
    refused = _compiled(QueryFilter("orders.qty", Op.GT, (value,)), dialect)
    assert time.process_time() - started < 0.5
    assert isinstance(refused, ComposeRefusal), str(refused)[:200]
    assert refused.reason == RefusalReason.UNSUPPORTED_KIND
    assert "at most 38 digits" in refused.detail


@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
def test_a_wire_filter_number_that_fits_still_compiles(dialect: str) -> None:
    value = Decimal("12345678901234567890.123456789012345678")  # 38 digits
    assert not isinstance(_compiled(QueryFilter("orders.qty", Op.GT, (value,)), dialect), ComposeRefusal)


@pytest.mark.parametrize("token", ["1E+4400", "1E+1000000"])
def test_a_number_parameter_too_long_for_any_decimal_is_out_of_bounds(token: str) -> None:
    refused = validate_value(MetricParameter("threshold", ParamType.NUMBER), token)
    assert isinstance(refused, ComposeRefusal) and refused.reason == RefusalReason.OUT_OF_BOUNDS
    assert "more digits than a DECIMAL holds" in refused.detail


def test_a_number_parameter_too_precise_for_any_decimal_is_refused_before_it_is_written_out() -> None:
    # Too many digits after the point is unsupported_kind, as for a 39-digit fraction.
    started = time.process_time()
    refused = validate_value(MetricParameter("threshold", ParamType.NUMBER), "1E-1000000")
    assert time.process_time() - started < 0.5
    assert isinstance(refused, ComposeRefusal) and refused.reason == RefusalReason.UNSUPPORTED_KIND


def test_a_trino_filter_number_too_long_is_refused_by_the_literal_check_before_formatting() -> None:
    refused = _number_literal(_coerce_number("1E+1000000"), TRINO)
    assert isinstance(refused, ComposeRefusal) and refused.detail == "literals hold at most 38 digits"


@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
def test_an_integer_of_39_digits_is_refused_and_one_of_38_compiles(dialect: str) -> None:
    # 10**38 has 39 digits but fewer than 128 bits (2**127 is about 1.7e38).
    refused = _compiled(QueryFilter("orders.qty", Op.GT, (10**38,)), dialect)
    assert isinstance(refused, ComposeRefusal) and refused.reason == RefusalReason.UNSUPPORTED_KIND, refused
    assert not isinstance(_compiled(QueryFilter("orders.qty", Op.GT, (10**38 - 1,)), dialect), ComposeRefusal)
