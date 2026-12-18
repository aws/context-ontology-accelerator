# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from dataclasses import replace

import pytest
from coa_serve.models import InvokeRequest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.spacy import SpacyMatcher

from .test_orchestrator_fragment import _DEF, _fragment_orch, _second_space_def

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize(
    ("subject", "expected"), [("housemates", False), ("individuals", True), ("housemates and individuals", False)]
)
async def test_a_matcher_proposing_only_an_individual_cannot_answer_for_housemates(
    subject: str, expected: bool, restricted: bool
) -> None:
    housemate = _second_space_def()
    housemate = replace(housemate, member_space=replace(housemate.member_space, subject=("housemate",)))
    individual = replace(_DEF, member_space=replace(_DEF.member_space, subject=("individual",)))

    class IndividualMatcher:
        async def match(self, question, definitions, values, language):
            if definitions[0] == individual:
                return await SpacyMatcher().match("which individuals listen to jazz", definitions, values, language)
            return MatchDecline("no matching housemate cohort")

    orch = _fragment_orch(definitions=(housemate, individual))
    orch._fragment_matcher = IndividualMatcher()
    profile = {"allowedMetrics": [individual.metric_id]} if restricted else {}
    await orch.resolve(InvokeRequest(query=f"which {subject} listen to jazz", namespace="demo", profile=profile))
    assert orch._query_executor.execute.await_count == int(expected)
    if expected:
        query = orch._query_executor.execute.await_args
        assert query.kwargs["data_source_id"] == individual.data_source_id
        assert "FROM members" in query.args[0]
