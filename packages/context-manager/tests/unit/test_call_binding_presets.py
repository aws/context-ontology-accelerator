# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Binding refuses an undeclared preset, and treats measure-parameter presets like any other."""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_serve.tier1.call_binding import bind_condition
from coa_serve.tier1.metric_types import (
    Agg,
    ComposeRefusal,
    Condition,
    Filter,
    FragmentMetric,
    MetricMeasure,
    MetricParameter,
    Op,
    ParamType,
    RefusalReason,
)

pytestmark = pytest.mark.unit

SPEND = FragmentMetric(
    name="spend",
    filters=(Filter("m.topic", Op.EQ, param="topic"),),
    parameters={"topic": MetricParameter("topic", ParamType.ENTITY, entity_class="topic")},
    measures={
        "total": MetricMeasure(
            name="total",
            agg=Agg.SUM,
            column="m.amount",
            parameters={"floor": MetricParameter("floor", ParamType.NUMBER)},
        )
    },
    presets={"big spenders": {"floor": "5"}},
)


def _refusal(result: object) -> RefusalReason:
    assert isinstance(result, ComposeRefusal), result
    return result.reason


def test_undeclared_preset_is_refused() -> None:
    # The binding layer checks preset values, even if the caller did not check them.
    assert _refusal(bind_condition(SPEND, "zealots", {"topic": "jazz"})) == "unknown_preset"


def test_measure_parameter_preset_equal_to_the_caller_value_is_accepted() -> None:
    bound = bind_condition(SPEND, "big spenders", {"topic": "jazz", "floor": Decimal(5)})
    assert isinstance(bound, Condition), bound
    assert bound.params["floor"] == Decimal(5)


def test_measure_parameter_value_of_the_wrong_type_is_refused() -> None:
    assert _refusal(bind_condition(SPEND, None, {"topic": "jazz", "floor": "5"})) == "invalid_type"
