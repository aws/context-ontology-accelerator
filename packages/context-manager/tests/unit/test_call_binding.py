# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Binding a structured metric call: preset values, caller values and their conflicts."""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_serve.tier1.call_binding import bind_condition
from coa_serve.tier1.metric_types import (
    ComposeRefusal,
    Condition,
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MetricParameter,
    Op,
    ParamType,
    RefusalReason,
    Relationship,
)

pytestmark = pytest.mark.unit

AFFINITY = FragmentMetric(
    name="affinity",
    joins=(Join("affinities", "a", (JoinOn("a.member_id", "m.member_id"),), Relationship.ONE_TO_MANY),),
    filters=(
        Filter("a.topic", Op.EQ, param="topic"),
        Filter("a.score", Op.GTE, param="threshold"),
        Filter("a.evidence", Op.EQ, param="evidence"),
    ),
    parameters={
        "topic": MetricParameter("topic", ParamType.ENTITY, entity_class="topic"),
        "threshold": MetricParameter("threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1),
        "evidence": MetricParameter(
            "evidence", ParamType.ENUM, default="observed", allowed_values=("observed", "modeled")
        ),
    },
    presets={"fanatics": {"threshold": "0.8"}, "anyone": {"threshold": "0"}},
)


def _refusal(result: object) -> RefusalReason:
    assert isinstance(result, ComposeRefusal), result
    return result.reason


def test_preset_values_fill_unsupplied_parameters() -> None:
    bound = bind_condition(AFFINITY, "fanatics", {"topic": "jazz"})
    assert isinstance(bound, Condition), bound
    assert bound.params == {"threshold": Decimal("0.8"), "topic": "jazz"}


def test_caller_value_equal_to_the_preset_is_accepted() -> None:
    bound = bind_condition(AFFINITY, "fanatics", {"topic": "jazz", "threshold": Decimal("0.8")})
    assert isinstance(bound, Condition), bound


def test_caller_value_conflicting_with_the_preset_is_refused() -> None:
    # The fanatics preset fixes threshold 0.8; an explicit 0.5 conflicts.
    assert (
        _refusal(bind_condition(AFFINITY, "fanatics", {"topic": "jazz", "threshold": Decimal("0.5")}))
        == "binding_conflict"
    )


def test_conflict_by_one_part_in_ten_to_the_nineteenth_is_refused() -> None:
    # Preset equality is exact, never rounded through a float.
    supplied = {"topic": "jazz", "threshold": Decimal("0.8000000000000000001")}
    assert _refusal(bind_condition(AFFINITY, "fanatics", supplied)) == "binding_conflict"


def test_no_preset_binds_only_the_caller_values() -> None:
    bound = bind_condition(AFFINITY, None, {"topic": "jazz"})
    assert isinstance(bound, Condition), bound
    assert bound.params == {"topic": "jazz"}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("threshold", " 0.5"),  # Leading whitespace is refused in a numeric parameter.
        ("threshold", "0.9"),  # Numeric parameters require numbers, not numeric strings.
        ("threshold", True),  # A Boolean is not a numeric threshold.
        ("threshold", None),  # A required threshold cannot be null.
        ("threshold", float("nan")),  # A threshold must be finite.
        ("topic", 7),  # An IRI topic cannot be a number.
        ("topic", True),  # An IRI topic cannot be a Boolean.
        ("topic", None),  # A required topic cannot be null.
        ("evidence", 1),  # The evidence enum does not accept a number.
        ("evidence", None),  # A required evidence value cannot be null.
    ],
)
def test_caller_value_of_the_wrong_type_is_refused(name: str, value: object) -> None:
    supplied = {"topic": "jazz", name: value}
    assert _refusal(bind_condition(AFFINITY, None, supplied)) == "invalid_type"


@pytest.mark.parametrize(
    ("name", "value"),
    [("threshold", Decimal("0.5")), ("threshold", 1), ("threshold", 0.25), ("topic", "jazz"), ("evidence", "modeled")],
)
def test_caller_value_of_the_declared_type_is_bound(name: str, value: object) -> None:
    bound = bind_condition(AFFINITY, None, {"topic": "jazz", name: value})
    assert isinstance(bound, Condition), bound
    assert bound.params[name] == value


@pytest.mark.parametrize("value", [{"v": Decimal("0.5")}, [Decimal("0.5")]])
def test_container_value_is_refused_as_a_shape_error(value: object) -> None:
    # Lists and objects are refused where a scalar is required.
    assert _refusal(bind_condition(AFFINITY, None, {"topic": "jazz", "threshold": value})) == "invalid_shape"
