# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wording the deterministic matcher can't express declines finally, instead of answering another question.

Each question below used to be answered as a different question: a hedge or an aspect verb dropped
("hardly do yoga" read as "do yoga"), a slash or "and/or" read as AND, "outside" or "apart from" read as
"in", a sign or a percent dropped, a reversed range answered as empty, a negation that stopped short of
its own place qualifier. A final decline hands the question to Tier 2 with no second Tier 1 guess.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.matcher.spacy.matcher import _tagged, _unread_wording, match
from coa_serve.tier1.metric_types import ResolvedCall

from tests.unit.test_blind_pulsefit import _registry

pytestmark = pytest.mark.unit

UNREAD = [
    # hedges, frequency and aspect
    "how many members hardly do yoga",
    "how many members barely do yoga",
    "how many members rarely do yoga",
    "members who seldom do yoga",
    "members who might do yoga",
    "how many members stopped doing yoga",
    "members who used to do yoga",
    "members who no longer do yoga",
    "members who want to do yoga",
    "members who almost never do yoga",
    "members who do yoga daily",
    "members who do yoga twice",
    "members who did yoga recently",
    "members who do yoga sometimes",
    "members who do yoga occasionally",
    "nobody who does yoga",
    "members who do not just yoga",
    "members who do yoga and not just running",
    # a year with nothing saying what it dates
    "members who did yoga in 2022",
    # connectives that may mean OR
    "members who do yoga and/or running",
    "how many members do yoga and/or running",
    "members who do yoga / running",
    "members who do running/strength training",
    # exclusions read as inclusions
    "members outside the us",
    "members who do yoga outside london",
    "members who do yoga apart from london",
    "how many members do yoga apart from london",
    "members who never do yoga except in london",
    # negation scope
    "members who never did yoga in london",
    "members who have never done yoga in london",
    # numbers
    "members aged 30 to 20",
    "members aged between 60 and 20",
    "members aged 34-18",
    "members who signed up between 2023 and 2021",
    "members aged over -5",
    "members aged -5 to 10",
    "members aged over 40%",
]

STILL_ANSWERED = [
    "members who do yoga in london",
    "members who do yoga not in london",
    "members who do yoga but never in london",
    "members aged between 20 and 60",
    "members aged 18-34 who do yoga",
    "members aged over 40.5",
    "members who do yoga in the us",
    "members who do yoga except running",
    "members who do yoga and pilates",
]


@pytest.mark.parametrize("question", UNREAD)
def test_wording_the_matcher_cannot_express_declines_finally(question: str) -> None:
    result = match(question, _registry())
    assert isinstance(result, MatchDecline), f"{question!r} answered as {result}"
    assert result.final, f"{question!r} declined non-finally: {result.reason}"


@pytest.mark.parametrize("question", ["members who do yoga other than london"])
def test_wording_already_declined_stays_declined(question: str) -> None:
    assert isinstance(match(question, _registry()), MatchDecline)


@pytest.mark.parametrize("lead", ["after", "before", "since", "until", "as of"])
def test_a_year_dating_a_fact_after_any_lead_in_declines_finally(lead: str) -> None:
    result = match(f"members who did yoga {lead} 2022", _registry())
    assert isinstance(result, MatchDecline), f"{lead!r} answered as {result}"
    assert result.final


@pytest.mark.parametrize("question", STILL_ANSWERED)
def test_wording_the_matcher_reads_is_still_answered(question: str) -> None:
    assert isinstance(match(question, _registry()), ResolvedCall)


# Each answered before the lexicon went back to the base lists: "ever", the particle "up" and a request frame are in
# none of them, so the question declines rather than skip the word.
@pytest.mark.parametrize(
    "question",
    [
        "members who have ever done yoga",
        "members who signed up after 2022",
        "members who signed up in 2022",
        "could you tell me how many members do yoga",
        "would you show how many members do yoga",
        "i want to know how many members do yoga",
    ],
)
def test_a_word_no_list_names_declines(question: str) -> None:
    assert isinstance(match(question, _registry()), MatchDecline), question


@pytest.mark.parametrize("question", ["members who might do yoga", "members who want to do yoga"])
def test_a_modal_on_the_members_fact_still_declines(question: str) -> None:
    result = match(question, _registry())
    assert isinstance(result, MatchDecline) and result.final


@pytest.mark.parametrize(
    "question",
    [
        "members whose start date is in 2022",  # "start" as a noun names a field, it doesn't qualify a fact
        "members who joined on 7/19/2022",  # a date's slashes are not "either value"
    ],
)
def test_a_noun_or_a_date_is_not_unread_wording(question: str) -> None:
    registry = _registry()
    wtoks, texts, roles = _tagged(question, registry)
    assert _unread_wording(question, wtoks, texts, roles, registry) is None


def test_a_period_after_an_amount_declines_as_unread_wording() -> None:
    # An earlier version read "$200k PER YEAR" as the amount's unit. unread_wording is read only to decline, with no
    # exemption, so the safety list's "per year" declines it.
    registry = _registry()
    question = "members earning less than $200k per year who do yoga"
    wtoks, texts, roles = _tagged(question, registry)
    assert isinstance(_unread_wording(question, wtoks, texts, roles, registry), MatchDecline)
