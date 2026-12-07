# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolving bound conditions into one call: one shared member identity, one or two conditions."""

from __future__ import annotations

import pytest
from coa_serve.tier1.call_binding import bind_condition, resolve_call
from coa_serve.tier1.metric_types import (
    ComposeRefusal,
    Condition,
    Filter,
    FragmentMetric,
    MemberSpace,
    MetricParameter,
    Op,
    ParamType,
    Read,
    RefusalReason,
    ResolvedCall,
)

pytestmark = pytest.mark.unit

AFFINITY = FragmentMetric(
    name="affinity",
    filters=(Filter("m.topic", Op.EQ, param="topic"),),
    parameters={"topic": MetricParameter("topic", ParamType.ENTITY, entity_class="topic")},
)
_MEMBERS = MemberSpace(source_table="members", member_key="m.member_id")
_BY_REGION = MemberSpace(source_table="members", member_key="m.region")


def _bound(space: MemberSpace = _MEMBERS) -> tuple[MemberSpace, Condition]:
    condition = bind_condition(AFFINITY, None, {"topic": "jazz"})
    assert isinstance(condition, Condition)
    return space, condition


def _refusal(result: object) -> RefusalReason:
    assert isinstance(result, ComposeRefusal), result
    return result.reason


def test_conditions_sharing_a_member_space_resolve_to_one_call() -> None:
    call = resolve_call(Read.COUNT, [_bound(), _bound()])
    assert isinstance(call, ResolvedCall), call
    assert call.space == _MEMBERS and call.read is Read.COUNT and len(call.conditions) == 2


def test_conditions_with_different_member_keys_are_refused() -> None:
    # Affinity binds m.member_id, while segment_by_region binds m.region.
    assert _refusal(resolve_call(Read.MEMBERS, [_bound(), _bound(_BY_REGION)])) == "incompatible_member"


@pytest.mark.parametrize("count", [0, 9])
def test_a_call_takes_one_to_eight_conditions(count: int) -> None:  # 8 by default
    assert _refusal(resolve_call(Read.MEMBERS, [_bound()] * count)) == "unsupported_composition"
