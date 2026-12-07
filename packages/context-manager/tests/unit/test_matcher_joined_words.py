# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A word joined by a hyphen or dash is never dropped as filler by the deterministic matcher, whatever spaCy tags it:
"non‑Netflix" (a non-breaking hyphen) declines as "non-Netflix" does, rather than answering the Hulu households."""

from __future__ import annotations

import asyncio

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.metric_types import ResolvedCall

from tests.unit.tier1_test_stubs import _defs, _values

pytestmark = pytest.mark.unit


def _match(question: str) -> object:
    return asyncio.run(SpacyMatcher().match(question, _defs(), _values(), "en"))


@pytest.mark.parametrize("join", ["-", "‐", "‑", "­"])
def test_a_joined_negation_is_never_dropped(join: str) -> None:
    assert isinstance(_match(f"non{join}Netflix households that use Hulu"), MatchDecline)


def test_a_plain_question_still_answers() -> None:
    assert isinstance(_match("households that use Hulu"), ResolvedCall)
