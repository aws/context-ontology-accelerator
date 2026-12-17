# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Whether a condition and a metric's filter leave a member: the interval boundaries and the caller-dimension guard."""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_serve.tier1.caller_dimensions import with_dimensions
from coa_serve.tier1.composer.regions import Atom, leaves_no_member
from coa_serve.tier1.metric_types import Condition, Filter, FragmentMetric, MemberSpace, Op, Polarity, ResolvedCall

pytestmark = pytest.mark.unit

H = Decimal(100)


def _atom(op: Op, value: Decimal = H) -> Atom:
    return Atom(None, "spend", op, value)


@pytest.mark.parametrize(
    ("metric_op", "condition_op", "empty"),
    [
        (Op.GT, Op.LTE, True),  # > 100 and <= 100: nothing is both
        (Op.GTE, Op.LTE, False),  # >= 100 and <= 100: exactly 100
        (Op.GTE, Op.LT, True),  # >= 100 and < 100
        (Op.GT, Op.LT, True),
        (Op.GT, Op.GTE, False),  # the narrower bound holds
        (Op.LT, Op.LTE, False),
        (Op.LT, Op.GTE, True),
        (Op.LTE, Op.GTE, False),
        (Op.LTE, Op.GT, True),
        (Op.EQ, Op.GT, True),  # 100 is not above 100
        (Op.EQ, Op.GTE, False),
    ],
)
def test_two_included_comparisons_on_one_field_are_empty_exactly_when_their_bounds_exclude_each_other(
    metric_op: Op, condition_op: Op, empty: bool
) -> None:
    assert leaves_no_member([[_atom(metric_op)]], [_atom(condition_op)], excluded=False) is empty


@pytest.mark.parametrize(
    ("metric", "condition", "implied"),
    [
        ((Op.GT, Decimal(100)), (Op.GT, Decimal(100)), True),
        ((Op.GT, Decimal(100)), (Op.GTE, Decimal(100)), True),  # above 100 is at least 100
        ((Op.GTE, Decimal(100)), (Op.GT, Decimal(100)), False),  # 100 itself is left
        ((Op.GT, Decimal(100)), (Op.GT, Decimal(50)), True),
        ((Op.GT, Decimal(100)), (Op.GT, Decimal(500)), False),
        ((Op.LT, Decimal(100)), (Op.LTE, Decimal(100)), True),
        ((Op.LT, Decimal(100)), (Op.LT, Decimal(200)), True),
        ((Op.LT, Decimal(100)), (Op.LT, Decimal(50)), False),
        ((Op.LTE, Decimal(100)), (Op.LT, Decimal(100)), False),  # exactly 100 is left
        ((Op.LTE, Decimal(100)), (Op.LTE, Decimal(100)), True),
        ((Op.LT, Decimal(100)), (Op.LT, Decimal(100)), True),
    ],
)
def test_an_excluded_condition_leaves_no_member_exactly_when_the_filter_implies_it(
    metric: tuple[Op, Decimal], condition: tuple[Op, Decimal], implied: bool
) -> None:
    assert leaves_no_member([[_atom(*metric)]], [_atom(*condition)], excluded=True) is implied


def test_a_bound_on_each_side_is_empty_only_when_the_interval_is_empty() -> None:
    metric = [[_atom(Op.GT, Decimal(10)), _atom(Op.LT, Decimal(20))]]
    assert leaves_no_member(metric, [_atom(Op.GTE, Decimal(20))], excluded=False) is True
    assert leaves_no_member(metric, [_atom(Op.GTE, Decimal(19))], excluded=False) is False
    assert leaves_no_member(metric, [_atom(Op.LTE, Decimal(10))], excluded=False) is True


@pytest.mark.parametrize(
    ("first", "second", "against"),
    [(Op.GTE, Op.GT, Op.LTE), (Op.GT, Op.GTE, Op.LTE), (Op.LTE, Op.LT, Op.GTE), (Op.LT, Op.LTE, Op.GTE)],
)
def test_the_stricter_of_two_equal_bounds_wins_whichever_comes_first(first: Op, second: Op, against: Op) -> None:
    metric = [[_atom(first)], [_atom(second)]]
    assert leaves_no_member(metric, [_atom(against)], excluded=False) is True


@pytest.mark.parametrize("op", [Op.NE, Op.GT])
def test_an_unknown_value_or_an_unequal_comparison_is_not_decided(op: Op) -> None:
    unknown = Atom(None, "spend", op, None)
    assert leaves_no_member([[_atom(Op.GT)]], [unknown], excluded=False) is None
    assert leaves_no_member([[_atom(Op.NE)]], [_atom(Op.GT)], excluded=False) is None


def _call(*conditions: Condition, logic: str = "AND") -> ResolvedCall:
    space = MemberSpace(source_table="members", member_key="m.id", dimensions={"country": "m.country"})
    return ResolvedCall(space=space, conditions=conditions, logic=logic)


def _genre(name: str) -> Condition:
    return Condition(FragmentMetric(name=name), {})


def test_the_callers_dimensions_are_not_added_to_an_or_of_conditions() -> None:
    either = _call(_genre("jazz"), _genre("rock"), logic="OR")
    assert isinstance(with_dimensions(either, {"country": "NO"}), str)
    # One condition has no OR to widen: the dimension is ANDed, and the call is no longer an OR.
    single = with_dimensions(_call(_genre("jazz"), logic="OR"), {"country": "NO"})
    assert isinstance(single, ResolvedCall) and single.logic == "AND" and len(single.conditions) == 2
    added = single.conditions[1]
    assert added.metric.name == "attr:country" and added.metric.filters == (Filter("m.country", Op.EQ, value="NO"),)
    assert added.polarity is Polarity.INCLUDE
