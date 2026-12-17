# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A threshold written without its leading zero keeps its point: ".99" is 0.99, never 99."""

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
    space = MemberSpace(source_table="housemates", member_key="h.id", subject=("housemates", "people"))
    reg = MetricRegistry(space, MappingValueResolver({"youtube": "app"}, {}))
    metric = FragmentMetric(
        name="app_affinity",
        joins=(Join("app_usage", "x", (JoinOn("x.housemate_id", "h.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("x.name", Op.EQ, param="value"), Filter("x.score", Op.GT, param="threshold")),
        parameters={
            "value": MetricParameter("value", ParamType.ENUM, entity_class="app", allowed_values=("youtube",)),
            "threshold": MetricParameter("threshold", ParamType.NUMBER, default="50"),
        },
    )
    reg.add(metric, triggers=("have", "use"))
    return reg


def _threshold(question: str) -> object:
    result = match(question, _registry())
    if isinstance(result, MatchDecline):
        return None
    assert isinstance(result, ResolvedCall), result
    return result.conditions[-1].params.get("threshold")


@pytest.mark.parametrize(("written", "read"), [("0.99", "0.99"), ("$.99", "0.99"), ("(.5)", "0.5"), ('".5"', "0.5")])
def test_a_leading_decimal_resolves_to_its_value(written: str, read: str) -> None:
    """ ">.5" keeps half the scale and ">5" keeps almost none."""
    assert _threshold(f"people who have YouTube above {written}") == read


@pytest.mark.parametrize("written", [".99", "($.99)"])
def test_a_leading_decimal_the_tagger_leaves_unread_is_declined_never_read_as_a_whole_number(written: str) -> None:
    assert _threshold(f"people who have YouTube above {written}") is None
