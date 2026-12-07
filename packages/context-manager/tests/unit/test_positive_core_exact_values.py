# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Number parameters on the native composer compare and render as exact decimals."""

from __future__ import annotations

import math
from decimal import Decimal

import pytest
from coa_serve.tier1.call_binding import bind_condition
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.metric_types import (
    ComposeOk,
    ComposeRefusal,
    Condition,
    Filter,
    FragmentMetric,
    MemberSpace,
    MetricParameter,
    Op,
    ParamType,
    RefusalReason,
    ResolvedCall,
)

pytestmark = pytest.mark.unit

_HUGE = Decimal("9007199254740993.0000000000000000001")
_SPACE = MemberSpace("members", "m.member_id")


def _amount(
    default: object = None, minimum: object = None, maximum: object = None, presets: dict | None = None
) -> FragmentMetric:
    parameter = MetricParameter("amount", ParamType.NUMBER, default, minimum, maximum)  # type: ignore[arg-type]
    return FragmentMetric(
        "amount",
        filters=(Filter("m.amount", Op.GTE, param="amount"),),
        parameters={"amount": parameter},
        presets=presets or {},
    )


def _sql(metric: FragmentMetric, params: dict[str, object] | None = None) -> str:
    result = compose(ResolvedCall(_SPACE, (Condition(metric, params or {}),)))
    assert isinstance(result, ComposeOk), result
    return result.sql


def test_parameter_retains_decimal_bounds_without_float_coercion() -> None:
    parameter = MetricParameter("minimum", ParamType.NUMBER, None, _HUGE, _HUGE)  # type: ignore[arg-type]
    assert isinstance(parameter.minimum, Decimal) and parameter.minimum == _HUGE
    assert isinstance(parameter.maximum, Decimal) and parameter.maximum == _HUGE
    assert parameter.allowed_values == ()
    assert parameter.entity_class == ""


def test_number_bounds_compare_as_exact_decimals() -> None:
    metric = _amount(minimum=_HUGE, maximum=_HUGE)
    assert _sql(metric, {"amount": _HUGE}).endswith(
        " >= CAST('9007199254740993.0000000000000000001' AS DECIMAL(35, 19)))"
    )
    below = compose(ResolvedCall(_SPACE, (Condition(metric, {"amount": 9007199254740993}),)))
    assert isinstance(below, ComposeRefusal) and below.reason is RefusalReason.OUT_OF_BOUNDS


@pytest.mark.parametrize("value", [Decimal("40.0000000000000000001"), "40.0000000000000000001"])
def test_value_just_past_an_inclusive_bound_is_out_of_bounds(value: object) -> None:
    result = compose(ResolvedCall(_SPACE, (Condition(_amount(maximum=40), {"amount": value}),)))
    assert isinstance(result, ComposeRefusal) and result.reason is RefusalReason.OUT_OF_BOUNDS


def test_decimal_default_renders_without_float_rounding() -> None:
    assert _sql(_amount(default=Decimal("0.8000000000000000001"))).endswith(
        " >= CAST('0.8000000000000000001' AS DECIMAL(19, 19)))"
    )


@pytest.mark.parametrize(
    ("value", "literal"),
    [
        # Fractional numbers are typed for Athena, which reads a bare decimal as DOUBLE.
        (Decimal("1E-7"), "CAST('0.0000001' AS DECIMAL(7, 7))"),
        (Decimal("-1E-7"), "CAST('-0.0000001' AS DECIMAL(7, 7))"),
        (Decimal("3E+1"), "30"),
        ("0.8000000000000000001", "CAST('0.8000000000000000001' AS DECIMAL(19, 19))"),
    ],
)
def test_number_literals_render_in_fixed_point(value: object, literal: str) -> None:
    assert _sql(_amount(), {"amount": value}).endswith(f" >= {literal})")


@pytest.mark.parametrize(
    ("caller", "conflict"),
    [(0.8, True), (Decimal("0.8"), True), (Decimal("0.80000000000000000010"), False)],
)
def test_preset_and_caller_compare_as_exact_decimals(caller: object, conflict: bool) -> None:
    metric = _amount(presets={"edge": {"amount": Decimal("0.8000000000000000001")}})
    bound = bind_condition(metric, "edge", {"amount": caller})
    assert isinstance(bound, ComposeRefusal) is conflict
    if conflict:
        assert isinstance(bound, ComposeRefusal) and bound.reason is RefusalReason.BINDING_CONFLICT


@pytest.mark.parametrize(
    "value", [True, False, math.nan, math.inf, -math.inf, Decimal("NaN"), Decimal("Infinity"), "30"]
)
def test_caller_number_refuses_bool_nonfinite_and_string(value: object) -> None:
    bound = bind_condition(_amount(), None, {"amount": value})
    assert isinstance(bound, ComposeRefusal) and bound.reason is RefusalReason.INVALID_TYPE
