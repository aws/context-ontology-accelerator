# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Sequence
from dataclasses import replace

import pytest
from coa_serve.models import InvokeRequest
from coa_serve.tier1.fragment_serve import group_definitions
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.base import MatchResult
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.metric_types import MetricDefinition
from coa_serve.tier1.values import ValueResolver

from .test_orchestrator_fragment import _DEF, _fragment_orch, _second_space_def

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize(
    ("subject", "expected"), [("households", False), ("individuals", True), ("households and individuals", False)]
)
async def test_a_matcher_proposing_only_an_individual_cannot_answer_for_households(
    subject: str, expected: bool, restricted: bool
) -> None:
    household = _second_space_def()
    household = replace(household, member_space=replace(household.member_space, subject=("household",)))
    individual = replace(_DEF, member_space=replace(_DEF.member_space, subject=("individual",)))

    class IndividualMatcher:
        async def match(
            self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
        ) -> MatchResult:
            if definitions[0] == individual:
                return await SpacyMatcher().match("which individuals listen to jazz", definitions, values, language)
            return MatchDecline("no matching household cohort")

    orch = _fragment_orch(definitions=(household, individual), fragment_matcher=IndividualMatcher())
    profile = {"allowedMetrics": [individual.metric_id]} if restricted else {}
    await orch.resolve(InvokeRequest(query=f"which {subject} listen to jazz", namespace="demo", profile=profile))
    assert orch._query_executor.execute.await_count == int(expected)
    if expected:
        query = orch._query_executor.execute.await_args
        assert query.kwargs["data_source_id"] == individual.data_source_id
        assert "FROM members" in query.args[0]


@pytest.mark.parametrize(
    ("subject", "expected"), [("TV households", True), ("TV household", True), ("TV households and households", False)]
)
def test_overlapping_member_names_consume_the_longest_span(subject: str, expected: bool) -> None:
    tv = replace(_DEF, member_space=replace(_DEF.member_space, subject=("TV households",)))
    other = _second_space_def()
    plain = replace(other, member_space=replace(other.member_space, subject=("households",)))
    assert group_definitions([tv, plain], f"which {subject} listen to jazz") == ([[tv]] if expected else [])


def test_crossing_subjects_choose_the_longest_phrase() -> None:
    tv = replace(_DEF, member_space=replace(_DEF.member_space, subject=("TV households",)))
    other = _second_space_def()
    fans = replace(other, member_space=replace(other.member_space, subject=("households watching jazz",)))
    assert group_definitions([tv, fans], "which TV households watching jazz qualify?") == [[fans]]


def test_shorter_bridging_subject_cannot_suppress_independent_groups() -> None:
    def member_group(subject: str) -> MetricDefinition:
        return replace(
            _DEF, member_space=replace(_DEF.member_space, source_table=subject.replace(" ", "_"), subject=(subject,))
        )

    west, bridge, sports = map(
        member_group, ["west coast tv households", "households with sports", "sports club members"]
    )
    question = "which west coast tv households with sports club members listen to jazz?"
    assert group_definitions([west, sports], question) == []
    assert group_definitions([west, bridge, sports], question) == []
