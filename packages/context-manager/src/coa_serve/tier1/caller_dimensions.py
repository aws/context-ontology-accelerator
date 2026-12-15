# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The caller's ``options.dimensions`` as member filters on a shaped Tier 1 call.

A caller states filters out of band (``dimensions = [country = NO]``); a Tier 1 answer that leaves one out answers
another question at full confidence. Each dimension is added to the shaped call as a condition on the member
dimension of that name, whichever route composes it (the fragment route's SQL or the governed route's call). A
dimension that is not a member dimension of the call's member space, or that the call cannot take beside what the
question already says, gives no call: the caller declines Tier 1 and the tiers after it answer.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from coa_serve.tier1.metric_types import Condition, Filter, FragmentMetric, Op, Polarity, ResolvedCall
from coa_serve.tier1.values import normalize_label

ATTRIBUTE_PREFIX = "attr:"  # the matcher's name for a condition on a member dimension ("in Canada")


def with_dimensions(call: ResolvedCall, dimensions: object) -> ResolvedCall | str:
    """``call`` with each of the caller's ``dimensions`` as a member filter, or the reason it cannot take them.

    ``dimensions`` is the request's name -> value mapping (``InvokeRequest`` validates it); anything else is refused.
    """
    if not dimensions:
        return call
    if not isinstance(dimensions, Mapping):
        return f"dimensions must be a mapping, got {type(dimensions).__name__}"
    space = call.space
    own = {n.casefold(): (n, c) for n, c in space.dimensions.items() if c.split(".", 1)[0] == space.alias}
    items = len(call.conditions) + len(call.groups)
    if call.logic == "OR" and items > 1:
        return "the caller's dimensions cannot be added to an OR of conditions"
    added: list[Condition] = []
    for name, value in dimensions.items():
        member = own.get(str(name).casefold())
        if member is None:
            return f"dimension {name!r} is not a member dimension"
        dimension, column = member
        clash = [c for c in call.every_condition() if c.metric.name == f"{ATTRIBUTE_PREFIX}{dimension}"]
        if clash:
            if all(_states(c, value) for c in clash):
                continue  # the question already says what the caller says
            return f"the question and the caller's dimension {name!r} both filter {dimension}"
        metric = FragmentMetric(name=f"{ATTRIBUTE_PREFIX}{dimension}", filters=(Filter(column, Op.EQ, value=value),))
        added.append(Condition(metric, params={}, polarity=Polarity.INCLUDE))
    if not added:
        return call
    return replace(call, conditions=(*call.conditions, *added), logic="AND")


def _states(condition: Condition, value: object) -> bool:
    """Whether ``condition`` is the plain equality ``dimension = value``."""
    filters = condition.metric.filters
    if condition.polarity is not Polarity.INCLUDE or len(filters) != 1 or filters[0].op is not Op.EQ:
        return False
    return normalize_label(str(filters[0].value)) == normalize_label(str(value))
