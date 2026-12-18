# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The spaCy registry is built from declared triggers; the model stage stands aside for unread columns."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.llm import LLMMatcher
from coa_serve.tier1.matcher.spacy import build_registry
from coa_serve.tier1.matcher.timing import measuring

from .test_llm_matcher import _defs, _values

pytestmark = pytest.mark.unit


def _phrases(definitions) -> set[tuple[str, ...]]:
    registry = build_registry(definitions, _values())
    assert registry is not None
    return {p.tokens for p in registry._phrases}


def test_a_definition_with_declared_triggers_registers_them_not_its_synonyms() -> None:
    declared = [replace(d, triggers=["streams on"], synonyms=["use"]) for d in _defs()]
    phrases = _phrases(declared)
    assert ("streams", "on") in phrases and ("use",) not in phrases


def test_a_definition_without_triggers_registers_its_synonyms() -> None:
    assert ("use",) in _phrases(_defs())


def test_a_member_space_with_no_metric_still_gives_the_registry_its_space() -> None:
    member_only = [replace(d, fragment=None) for d in _defs()]
    registry = build_registry(member_only, _values())
    assert registry is not None and registry.space is member_only[0].member_space


class _Unread:
    """A value index that could not read every column of one class."""

    incomplete_classes = frozenset({"streaming_app"})

    def __init__(self) -> None:
        self._inner = _values()

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


async def test_the_model_stage_leaves_the_reading_to_the_trigger_when_columns_are_unread() -> None:
    extractor = AsyncMock()
    with measuring() as timing:
        decided = await LLMMatcher(extractor).match("who uses Netflix", _defs(), _Unread(), "en")
    extractor.extract.assert_not_called()
    assert not timing.model_called
    assert isinstance(decided, MatchDecline) or decided.matched_by != "llm"


def _stated_number_decline(minimum: object) -> object:
    from coa_serve.tier1.matcher.llm import IntentGrounder, MetricCatalog
    from coa_serve.tier1.matcher.llm.intent import ProposedNumber

    definition = _defs()[0]
    threshold = replace(definition.fragment.parameters["threshold"], minimum=minimum)
    metric = replace(definition.fragment, parameters={**definition.fragment.parameters, "threshold": threshold})
    catalog = MetricCatalog.from_definitions([replace(definition, fragment=metric)])
    assert catalog is not None
    question = "who uses Netflix over 0.9"
    grounder = IntentGrounder(catalog, _values(), question)
    return grounder._stated_number(metric, "threshold", ProposedNumber(value=0.9, quote="over 0.9", comparator="gt"))


def test_a_stored_bound_that_is_no_number_declines_a_stated_number() -> None:
    declined = _stated_number_decline("abc")
    assert isinstance(declined, MatchDecline) and "not a plain finite number" in declined.reason


def test_a_stated_number_inside_its_stored_range_is_kept() -> None:
    assert _stated_number_decline(0) == 0.9
