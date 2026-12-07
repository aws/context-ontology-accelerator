# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 1 test helpers shared by the spaCy, grouping and cascade tests: a stub LLM matcher and two fixtures.

Kept apart from the LLM matcher's own tests, which are not in this release.
"""

from __future__ import annotations

from dataclasses import replace

from coa_serve.orchestrator import Orchestrator
from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.matcher.llm.validation import GroundedMatcher
from coa_serve.tier1.metric_types import (
    Condition,
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Read,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.value_index import build_resolver
from coa_serve.tier1.values import MappingValueResolver

from .test_orchestrator_fragment import _LISTENS, _SPACE


class StubLLM:
    """A stand-in for the LLM matcher: records each call and returns a fixed proposal (a ResolvedCall or a decline).

    Its calls carry ``matched_by="llm"``, as the LLM matcher's do.
    """

    name = "llm"

    def __init__(self, proposal=None) -> None:
        self.proposal = proposal if proposal is not None else MatchDecline("stub declined")
        self.calls: list[tuple] = []

    async def match(self, question, definitions, values, language):
        self.calls.append((question, tuple(definitions), values, language))
        if isinstance(self.proposal, ResolvedCall):
            return replace(self.proposal, matched_by="llm")
        return self.proposal


def _jazz_call(**overrides) -> ResolvedCall:
    call = ResolvedCall(space=_SPACE, conditions=(Condition(_LISTENS, params={"genre": "jazz"}),), read=Read.COUNT)
    return replace(call, **overrides)


def _with_fallback(orch: Orchestrator, stub: StubLLM) -> Orchestrator:
    """``orch`` with ``stub`` as the cascade's LLM matcher, wrapped as the orchestrator wraps it."""
    orch._llm_fallback = GroundedMatcher(stub)
    return orch


def _values():
    return build_resolver(
        {
            "streaming_app": {"Netflix", "Amazon Prime Video", "Hulu", "Disney+"},
            "state": {"Georgia", "Texas"},
            "signup_year": {2021, 2022},
        }
    )


_COHORT_SPACE = MemberSpace(
    source_table="households",
    member_key="h.id",
    dimensions={"state": "h.state", "income": "h.income", "age": "h.age", "youngest_child_age": "h.youngestChildAge"},
)
_COHORT_PRESETS = {
    "a lot of": {"threshold": "0.8"},
    "fairly often": {"threshold": "0.6"},
    "at least once": {"threshold": "0.0"},
}


def _cohort_affinity(name: str, cls_: str) -> FragmentMetric:
    return FragmentMetric(
        name=name,
        joins=(Join(f"{name}_affinity", "x", (JoinOn("x.household_id", "h.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("x.name", Op.EQ, param="value"), Filter("x.score", Op.GT, param="threshold")),
        parameters={
            "value": MetricParameter("value", ParamType.ENTITY, entity_class=cls_),
            "threshold": MetricParameter("threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1),
        },
        presets=_COHORT_PRESETS,
    )


_COHORT_METRICS = {
    "app": _cohort_affinity("app", "streaming_app"),
    "network": _cohort_affinity("network", "tv_network"),
    "brand": _cohort_affinity("brand", "advertised_brand"),
    "topic": _cohort_affinity("topic", "online_topic_content"),
    "with_kids": FragmentMetric(name="with_kids", filters=(Filter("h.childCount", Op.GTE, value=1),)),
}
_COHORT_DEFS = [
    MetricDefinition(
        metric_id=name,
        name=name,
        synonyms=["kids"] if name == "with_kids" else [],
        fragment=metric,
        member_space=_COHORT_SPACE,
    )
    for name, metric in _COHORT_METRICS.items()
]
_COHORT_VALUES = MappingValueResolver(
    {
        "fs1": "tv_network",
        "mtv": "tv_network",
        "fx": "tv_network",
        "disney+": "streaming_app",
        "fubo": "streaming_app",
        "lexus": "advertised_brand",
        "electric vehicle": "online_topic_content",
        "georgia": "state",
        "channel 4": "streaming_app",
    }
)


def _affinity_on(name: str, value: str, threshold: str | None = None) -> Condition:
    params: dict[str, object] = {"value": value} | ({"threshold": threshold} if threshold else {})
    return Condition(_COHORT_METRICS[name], params=params)


def _member(dimension: str, *bounds: tuple[Op, object]) -> Condition:
    filters = tuple(Filter(_COHORT_SPACE.dimensions[dimension], op, value=v) for op, v in bounds)
    return Condition(FragmentMetric(name=f"attr:{dimension}", filters=filters))


def _cohort_call(*conditions: Condition) -> ResolvedCall:
    return ResolvedCall(space=_COHORT_SPACE, conditions=conditions, read=Read.COUNT)


# The households catalog the spaCy wording tests share (formerly test_llm_wording._defs).
_HOUSEHOLDS = MemberSpace(
    source_table="households",
    member_key="h.id",
    dimensions={"state": "h.state", "occupantCount": "h.occupantCount", "signup_year": "h.signup_year"},
    numeric=("occupantCount",),
)


def _defs() -> list[MetricDefinition]:
    affinity = FragmentMetric(
        name="appAffinity",
        joins=(Join("app_usage", "x", (JoinOn("x.household_id", "h.id"),)),),
        filters=(Filter("x.name", Op.EQ, param="value"), Filter("x.score", Op.GT, param="threshold")),
        parameters={
            "value": MetricParameter("value", ParamType.ENTITY, entity_class="streaming_app"),
            "threshold": MetricParameter(
                "threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1, omit_when_negated=True
            ),
        },
        presets={"heavy": {"threshold": "0.8"}, "ever": {"threshold": "0.0"}},
    )
    subscription = FragmentMetric(
        name="appSubscription",
        joins=(Join("subscriptions", "s", (JoinOn("s.household_id", "h.id"),)),),
        filters=(Filter("s.name", Op.EQ, param="value"),),
        parameters={"value": MetricParameter("value", ParamType.ENTITY, entity_class="streaming_app")},
    )
    return [
        MetricDefinition(
            metric_id="m1",
            name="appAffinity",
            description="How much a household uses a streaming app.",
            synonyms=["use", "stream on"],
            data_source_id="ds-1",
            fragment=affinity,
            member_space=_HOUSEHOLDS,
        ),
        MetricDefinition(
            metric_id="m2",
            name="appSubscription",
            description="Household subscribes to an app.",
            synonyms=["subscribe to", "subscribes to"],
            data_source_id="ds-1",
            fragment=subscription,
            member_space=_HOUSEHOLDS,
        ),
    ]
