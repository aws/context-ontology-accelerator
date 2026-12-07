# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A grouped question never reads two negators on one clause as one.

"members who do yoga or running but not never boxing" means the boxers stay in. Read as a single exclusion
it would answer NOT boxing, the opposite. The flat matcher declines a double negation outright, so the
grouped reader declines it too, finally.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.spacy import grouping
from coa_serve.tier1.matcher.spacy.grouping import Mark, Token
from coa_serve.tier1.matcher.spacy.matcher import match
from coa_serve.tier1.metric_types import Condition, FragmentMetric, MemberSpace, ResolvedCall

from tests.unit.test_matcher_negation import _registry

pytestmark = pytest.mark.unit

_SPACE = MemberSpace(source_table="members", member_key="m.id", subject=("members",))
_SPORTS = {"yoga", "running", "boxing"}


def _flat(text: str) -> ResolvedCall:
    """Each clause reads as one condition per sport it names; the question words read as none."""
    names = [w for w in text.split() if w in _SPORTS]
    return ResolvedCall(space=_SPACE, conditions=tuple(Condition(FragmentMetric(name=n)) for n in names))


def _tokens(sentence: str) -> list[Token]:
    marks = {"or": Mark.OR, "but": Mark.BUT, "not": Mark.NOT, "never": Mark.NOT}
    return [Token(w, marks.get(w, Mark.WORD)) for w in sentence.split()]


@pytest.mark.parametrize(
    "sentence",
    [
        "members who do yoga or running but not never boxing",
        "members who do yoga or running but never not boxing",
    ],
)
def test_a_double_negation_in_a_grouped_question_declines_finally(sentence: str) -> None:
    tokens = _tokens(sentence)
    assert grouping.shape(tokens)
    result = grouping.read(tokens, _flat)
    assert isinstance(result, MatchDecline), result
    assert result.final
    assert "double negation" in result.reason


def test_a_single_exclusion_is_still_read() -> None:
    tokens = _tokens("members who do yoga or running but not boxing")
    result = grouping.read(tokens, _flat)
    assert isinstance(result, ResolvedCall), result
    assert [c.metric.name for c in result.conditions] == ["boxing"]


@pytest.mark.parametrize(
    "sentence",
    [
        "how many customers bought toys or music but not never bought housewares",
        "how many customers bought toys or music but never not bought housewares",
    ],
)
def test_the_spacy_matcher_declines_a_grouped_double_negation(sentence: str) -> None:
    result = match(sentence, _registry())
    assert isinstance(result, MatchDecline) and result.final, result
