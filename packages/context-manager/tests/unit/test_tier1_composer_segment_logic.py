# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Members and count reads take 1 to 8 conditions in one AND or OR group.

``resolve_call`` takes the group's ``logic`` and a configurable ``max_conditions`` (default 8). The
composer keeps one EXISTS per condition on the member key; under OR they form one parenthesised group.
Exclusion stays out of scope, so an OR group with an EXCLUDE condition is refused.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_serve.tier1.call_binding import resolve_call
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.metric_types import ComposeOk, ComposeRefusal, Condition, Polarity, Read, RefusalReason

from .test_call_binding_composition import _bound
from .test_composer import _affinity_to, _call, _soccermoms

pytestmark = pytest.mark.unit

_JAZZ = Condition(_affinity_to(), {"topic": "jazz"})
_MOMS = Condition(_soccermoms(), {})
_AFFINITY = (
    "EXISTS (SELECT 1 FROM affinities a_{i} WHERE a_{i}.member_id = m.id AND a_{i}.topic_id = 'jazz'"
    " AND a_{i}.score > CAST('0.5' AS DECIMAL(1, 1)))"
)
_SOCCER = "EXISTS (SELECT 1 FROM members m_k{i} WHERE m_k{i}.id = m.id AND m_k{i}.segment = 'soccermom')"
_COUNT_HEAD = "SELECT COUNT(DISTINCT m.id) AS n\nFROM members m\nWHERE "


def _sql(*conditions: Condition, **kw) -> str:
    composed = compose(_call(*conditions, **kw))
    assert isinstance(composed, ComposeOk), composed
    return composed.sql


@pytest.mark.parametrize("count", [3, 8])
def test_up_to_eight_conditions_resolve(count: int) -> None:
    call = resolve_call(Read.MEMBERS, [_bound()] * count, logic="OR")
    assert not isinstance(call, ComposeRefusal), call
    assert len(call.conditions) == count and call.logic == "OR"


def test_the_default_logic_is_and() -> None:
    call = resolve_call(Read.MEMBERS, [_bound()] * 3)
    assert not isinstance(call, ComposeRefusal) and call.logic == "AND"


@pytest.mark.parametrize(("count", "limit"), [(9, None), (4, 3), (0, None)])
def test_beyond_the_ceiling_or_none_is_refused(count: int, limit: int | None) -> None:
    kw = {"max_conditions": limit} if limit is not None else {}
    refused = resolve_call(Read.MEMBERS, [_bound()] * count, **kw)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_COMPOSITION


def test_an_unknown_logic_is_refused() -> None:
    refused = resolve_call(Read.MEMBERS, [_bound()] * 2, logic="XOR")
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.NOT_IN_ENUM


def test_two_conditions_under_or_are_one_group() -> None:
    sql = _sql(_JAZZ, _MOMS, read=Read.COUNT, logic="OR")
    assert sql == _COUNT_HEAD + f"({_AFFINITY.format(i=0)} OR {_SOCCER.format(i=1)})"


def test_three_conditions_under_or_are_one_group() -> None:
    sql = _sql(_JAZZ, _MOMS, _JAZZ, read=Read.COUNT, logic="OR")
    assert sql == _COUNT_HEAD + f"({_AFFINITY.format(i=0)} OR {_SOCCER.format(i=1)} OR {_AFFINITY.format(i=2)})"


def test_three_conditions_under_and_are_anded_as_before() -> None:
    sql = _sql(_JAZZ, _MOMS, _JAZZ, read=Read.COUNT)
    assert sql == _COUNT_HEAD + " AND ".join([_AFFINITY.format(i=0), _SOCCER.format(i=1), _AFFINITY.format(i=2)])


def test_one_condition_under_or_is_the_and_text() -> None:
    assert _sql(_JAZZ, read=Read.COUNT, logic="OR") == _sql(_JAZZ, read=Read.COUNT)


def test_an_or_group_with_an_excluded_condition_is_refused() -> None:
    excluded = dataclasses.replace(_MOMS, polarity=Polarity.EXCLUDE)
    refused = compose(_call(_JAZZ, excluded, read=Read.COUNT, logic="OR"))
    assert (
        isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE
    )  # as the handler refuses it
