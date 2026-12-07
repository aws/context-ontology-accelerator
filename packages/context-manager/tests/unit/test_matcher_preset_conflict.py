# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A value that contradicts its preset's binding of the same parameter declines."""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.values import MappingValueResolver

pytestmark = pytest.mark.unit


def _registry() -> MetricRegistry:
    bought = FragmentMetric(
        name="bought",
        joins=(Join("orders", "o", (JoinOn("o.mid", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("o.category", Op.EQ, param="category"),),
        parameters={"category": MetricParameter("category", ParamType.ENTITY, entity_class="category")},
        presets={"toy buyers of": {"category": "toys"}},
    )
    values = MappingValueResolver({"toys": "category", "books": "category"})
    return MetricRegistry(MemberSpace(source_table="members", member_key="m.id"), values).add(bought)


def test_same_class_value_conflicting_with_the_preset_declines() -> None:
    assert isinstance(match("how many toy buyers of books", _registry()), MatchDecline)


def test_same_class_value_equal_to_the_preset_is_accepted() -> None:
    r = match("how many toy buyers of toys", _registry())
    assert isinstance(r, ResolvedCall), r
    assert r.conditions[0].params == {"category": "toys"}


def test_plain_trigger_without_a_preset_still_binds_the_value() -> None:
    r = match("how many bought books", _registry())
    assert isinstance(r, ResolvedCall), r
    assert r.conditions[0].params == {"category": "books"}
