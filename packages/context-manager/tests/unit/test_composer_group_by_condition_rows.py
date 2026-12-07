# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A group-by on a joined dimension is never decoupled from a condition on the same rows."""

from __future__ import annotations

import pytest
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.matcher.spacy.matcher import match
from coa_serve.tier1.metric_types import ComposeOk, ComposeRefusal, ResolvedCall

from tests.unit.test_blind_pulsefit import _registry

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "question",
    ["count members who do yoga by studio_city", "how many members do yoga in london by studio_city"],
)
def test_grouping_by_the_rows_a_condition_filters_is_refused(question: str) -> None:
    # The GROUP BY joins every workout of a member, so a yoga-in-London member was counted
    # under every city they ever visited. The matcher declines it, and the composer refuses
    # such a call from any matcher.
    decline = match(question, _registry())
    assert isinstance(decline, MatchDecline) and decline.final
    call = ResolvedCall(space=_registry().space, conditions=_conditions(question), group_by="studio_city")
    assert isinstance(compose(call), ComposeRefusal)


def _conditions(question: str) -> tuple:
    stripped = question.removesuffix(" by studio_city")
    call = match(stripped, _registry())
    assert isinstance(call, ResolvedCall)
    return call.conditions


@pytest.mark.parametrize(
    "question", ["count members who follow alex by studio_city", "how many members do yoga by country"]
)
def test_grouping_by_other_rows_still_composes(question: str) -> None:
    call = match(question, _registry())
    assert isinstance(call, ResolvedCall)
    assert isinstance(compose(call), ComposeOk)
