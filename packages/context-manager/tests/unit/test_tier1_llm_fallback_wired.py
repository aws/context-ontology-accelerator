# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The cascade's model stage answers on the fragment path: the orchestrator hands it the matcher itself.

The model proposes an intent and the grounder confirms it against the catalog; nothing wraps the matcher to decline
before the model is asked, so a question spaCy declines can still be answered.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.cascade import CascadeMatcher
from coa_serve.tier1.matcher.spacy import SpacyMatcher

from .test_orchestrator import _make_orchestrator
from .tier1_test_stubs import StubLLM, _jazz_call

pytestmark = pytest.mark.unit


def test_a_cascade_gives_the_orchestrator_its_model_matcher_unwrapped() -> None:
    llm = StubLLM()
    orch = _make_orchestrator(fragment_matcher=CascadeMatcher(SpacyMatcher(), llm))
    assert orch._llm_fallback is llm
    assert isinstance(orch._fragment_matcher, SpacyMatcher)


def test_a_matcher_that_is_not_a_cascade_has_no_model_stage() -> None:
    orch = _make_orchestrator(fragment_matcher=SpacyMatcher())
    assert orch._llm_fallback is None


async def test_the_model_stage_is_asked_and_its_call_comes_back() -> None:
    llm = StubLLM(_jazz_call())
    orch = _make_orchestrator(fragment_matcher=CascadeMatcher(SpacyMatcher(), llm))
    answered = await orch._llm_fallback.match("anything", [], None, "en")
    assert llm.calls and not isinstance(answered, MatchDecline)
