# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The governed Tier 1 trace shows where the time goes: catalog, one match per entity, the model call, the choice.

``t1.governed_match`` stays the parent total; ``t1.catalog``, ``t1.match`` (one per entity tried) and ``t1.choose``
are its parts, each with a measured duration, so "is it the model matcher?" is answered by one step's detail.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from coa_serve.models import InvokeRequest, TraceStep
from coa_serve.tier1.governed_route import GovernedTier1
from coa_serve.tier1.matcher.cascade import CascadeMatcher
from coa_serve.tier1.matcher.llm import LLMMatcher, ProposedIntent
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.trace import TraceCollector

from .metric_route_stub import route_client
from .test_governed_route import _body, _Route, _tier1
from .test_tier1_resolution_matrix import API, TOKEN, _c, _Reader, _views
from .tier1_matrix_fixtures import NS

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

PARTS = ("t1.catalog", "t1.match", "t1.choose")
MODEL_DELAY_S = 0.05


class _SlowModel:
    """A model stand-in that proposes one intent after a pause, and counts how often it was asked."""

    def __init__(self, intent: dict[str, Any]) -> None:
        self.intent = ProposedIntent.model_validate(intent)
        self.calls = 0

    async def extract(self, question: str, catalog: object, values: object, language: str) -> ProposedIntent:
        self.calls += 1
        await asyncio.sleep(MODEL_DELAY_S)
        return self.intent


async def _trace_of(question: str, matcher: Any, *, subscriber: bool = True) -> list[TraceStep]:
    client = route_client(lambda r: httpx.Response(200, json={"status": "ok", "value": 3}), API)
    tier1 = GovernedTier1(client, _Reader(_views(True, False, subscriber=subscriber)), matcher)  # type: ignore[arg-type]
    trace = TraceCollector()
    await tier1.resolve(InvokeRequest(query=question, namespace=NS, options={}), TOKEN, trace)
    return trace.steps


def _matches(steps: list[TraceStep]) -> dict[str, dict[str, Any]]:
    return {s.detail["entity"]: s.detail for s in steps if s.step == "t1.match"}


def _only(steps: list[TraceStep], step_id: str) -> TraceStep:
    (found,) = [s for s in steps if s.step == step_id]
    return found


# "recruited" is a word only the subscriber defines: the member's deterministic reading declines, the model is asked
# for the member (and reports the word unmapped); the subscriber's deterministic reading answers on its own.
INTENT = {"conditions": [_c("hobbyInterest", {"hobby": "Chess"}, preset="love")], "unmapped": ["recruited"]}
QUESTION = "how many recruited members love Chess"


async def test_a_question_one_entity_answers_and_another_hands_to_the_model_shows_each_part() -> None:
    model = _SlowModel(INTENT)
    steps = await _trace_of(QUESTION, CascadeMatcher(SpacyMatcher(), LLMMatcher(model)))
    ids = [s.step for s in steps]
    assert ids.count("t1.catalog") == 1 and ids.count("t1.match") == 4 and ids.count("t1.governed_match") == 1
    assert ids[0] == "t1.catalog" and ids[-2:] == ["t1.governed_match", "t1.evaluate"]
    assert model.calls == 1
    by_entity = _matches(steps)
    assert set(by_entity) == {"member", "subscriber", "person", "ticket"}
    member, subscriber = by_entity["member"], by_entity["subscriber"]
    # The member: the deterministic reading declined, the model was asked, and its time is its own.
    assert (member["status"], member["matcher"], member["modelCalled"]) == ("declined", "cascade→llm", True)
    assert "recruited" in member["reason"]
    assert member["spacyMs"] >= 0 and member["llmMs"] >= MODEL_DELAY_S * 1000 * 0.8
    # The subscriber: the deterministic reading answered on its own; no model was asked.
    assert (subscriber["status"], subscriber["matcher"], subscriber["modelCalled"]) == ("success", "spacy", False)
    assert subscriber["llmMs"] is None and subscriber["spacyMs"] >= 0
    # An entity whose deterministic decline the model matcher turned away without a call says so.
    person = by_entity["person"]
    assert person["matcher"] == "cascade→llm" and person["modelCalled"] is False and person["llmMs"] is None
    # One entity shaped it: nothing to choose between.
    assert "t1.choose" not in ids


async def test_the_parts_measure_their_own_time_and_add_up_to_the_governed_match() -> None:
    steps = await _trace_of(QUESTION, CascadeMatcher(SpacyMatcher(), LLMMatcher(_SlowModel(INTENT))))
    parts = [s for s in steps if s.step in PARTS]
    parent = _only(steps, "t1.governed_match")
    assert parts and all(s.duration_ms >= 0 for s in parts)
    # Each duration is truncated to whole milliseconds, so the parts may fall a little short of the total, and a
    # loaded runner adds scheduling time between them (12 ms on a GitHub runner).
    assert 0 <= parent.duration_ms - sum(s.duration_ms for s in parts) <= len(parts) + 50
    member = _only_match(steps, "member")
    assert member.detail["llmMs"] + member.detail["spacyMs"] <= member.duration_ms + 1


def _only_match(steps: list[TraceStep], entity: str) -> TraceStep:
    (found,) = [s for s in steps if s.step == "t1.match" and s.detail["entity"] == entity]
    return found


async def test_a_question_every_entity_declines_shows_each_decline() -> None:
    model = _SlowModel({"conditions": [], "unmapped": ["unicorns"]})
    steps = await _trace_of("how many members love unicorns", CascadeMatcher(SpacyMatcher(), LLMMatcher(model)))
    by_entity = _matches(steps)
    assert set(by_entity) == {"member", "subscriber", "person", "ticket"}
    for detail in by_entity.values():
        assert detail["status"] == "declined" and "unicorns" in detail["reason"]
        assert detail["spacyMs"] >= 0
        # The model is asked only for a question that names something the catalog knows: a flag, not a guess.
        assert (detail["llmMs"] is not None) == detail["modelCalled"]
    assert model.calls == sum(1 for d in by_entity.values() if d["modelCalled"])
    assert _only(steps, "t1.governed_match").status == "declined"
    assert not [s for s in steps if s.step == "t1.choose"]


async def test_the_model_matcher_alone_names_itself_and_times_its_call() -> None:
    model = _SlowModel(INTENT)
    steps = await _trace_of(QUESTION, LLMMatcher(model))
    member = _matches(steps)["member"]
    assert member["matcher"] == "llm" and member["spacyMs"] is None and member["modelCalled"] is True
    assert member["llmMs"] >= MODEL_DELAY_S * 1000 * 0.8


async def test_a_deterministic_matcher_alone_reports_no_model() -> None:
    steps = await _trace_of("how many members love Chess", SpacyMatcher(), subscriber=False)
    for detail in _matches(steps).values():
        assert detail["matcher"] == "spacy" and detail["modelCalled"] is False and detail["llmMs"] is None


async def test_several_entities_that_shaped_the_question_show_the_choice() -> None:
    steps = await _trace_of("how many members love Chess", SpacyMatcher())
    choose = _only(steps, "t1.choose")
    assert sorted(choose.detail["candidates"]) == ["member", "subscriber"]
    assert choose.detail["picked"] == "member" and choose.detail["by"] in {"subject", "table"}
    assert choose.duration_ms >= 0


async def test_an_ambiguous_question_shows_the_choice_with_no_pick() -> None:
    steps = await _trace_of("who loves Chess", SpacyMatcher())
    choose = _only(steps, "t1.choose")
    assert choose.detail["picked"] is None and choose.detail["by"] == "ambiguous"
    assert _only(steps, "t1.governed_match").status == "ambiguous"


async def test_the_catalog_step_says_whether_the_read_was_cold_or_cached_and_what_it_cost() -> None:
    route = _Route(_body(False))
    tier1 = _tier1(route)
    cold, warm = TraceCollector(), TraceCollector()
    for trace in (cold, warm):
        await tier1.resolve(
            InvokeRequest(query="how many customers bought jazz", namespace=NS, options={}),
            TOKEN,
            trace,
        )
    first, second = _only(cold.steps, "t1.catalog").detail, _only(warm.steps, "t1.catalog").detail
    assert first["cache"] == "cold" and second["cache"] == "hit"
    assert first["entities"] >= 1 and first["entities"] == second["entities"]
    assert first["catalogMs"] >= 0 and first["valueMs"] >= 0 and first["valueReads"] >= 0
    assert route.catalog_reads == 1


async def test_a_skipped_step_still_reports_the_catalog_part_and_no_matches() -> None:
    route = _Route(_body(True), catalog_status=500)
    trace = TraceCollector()
    tier1 = _tier1(route)
    await tier1.resolve(InvokeRequest(query="how many customers bought jazz", namespace=NS), TOKEN, trace)
    catalog = _only(trace.steps, "t1.catalog")
    assert catalog.status == "failed" and catalog.detail["entities"] == 0
    assert not [s for s in trace.steps if s.step == "t1.match"]
    assert _only(trace.steps, "t1.governed_match").status == "skipped"


async def test_the_new_details_are_json_and_name_no_physical_schema() -> None:
    steps = await _trace_of(QUESTION, CascadeMatcher(SpacyMatcher(), LLMMatcher(_SlowModel(INTENT))))
    text = json.dumps([s.model_dump(by_alias=True) for s in steps if s.step in PARTS])
    assert "source_table" not in text and "column" not in text.lower()


def test_the_step_ids_are_declared() -> None:
    from coa_serve.step_ids import StepId

    assert (StepId.T1_CATALOG, StepId.T1_MATCH, StepId.T1_CHOOSE) == PARTS


class _Throttled:
    """A model stand-in whose call raises after a pause."""

    async def extract(self, question: str, catalog: object, values: object, language: str) -> ProposedIntent:
        await asyncio.sleep(MODEL_DELAY_S)
        raise RuntimeError("throttled")


async def test_a_model_call_that_raised_still_counts_as_called_with_its_time() -> None:
    steps = await _trace_of(QUESTION, LLMMatcher(_Throttled()))
    member = _matches(steps)["member"]
    assert member["modelCalled"] is True and member["llmMs"] >= MODEL_DELAY_S * 1000 * 0.8
    assert "model call failed" in member["reason"]


async def test_an_entity_name_is_cut_like_a_reason() -> None:
    from coa_serve.tier1 import governed_route

    steps: list[TraceStep] = []

    class _Sink:
        def record(self, step: str, status: str, ms: int, detail: dict[str, Any] | None = None) -> None:
            steps.append(TraceStep(step=step, status=status, duration_ms=ms, detail=detail))

    from coa_serve.tier1.matcher.timing import MatchTiming

    view = SimpleNamespace(entity="e" * 1000)
    decline = governed_route._Decline("e" * 1000, "why")
    governed_route._record_match(_Sink(), view, MatchTiming(), SpacyMatcher, decline)  # type: ignore[arg-type]
    assert len(steps[0].detail["entity"]) <= 240


async def test_a_shaped_entity_lists_the_segments_and_value_labels_its_call_uses() -> None:
    steps = await _trace_of("how many members love Chess", SpacyMatcher())
    member = _matches(steps)["member"]
    assert member["status"] == "success" and "reason" not in member
    (use,) = member["segments"]
    assert use["segment"] == "hobbyInterest" and use["values"]["hobby"].casefold() == "chess"
    assert member["segmentCount"] == 1 and member["read"] == "count"
    # A value label, never the stored form (a graph value is stored as its IRI).
    assert "https://" not in json.dumps(member)
    assert "confidenceCap" not in member  # a deterministic reading is not capped


async def test_a_model_read_entity_lists_its_segments_and_the_confidence_cap() -> None:
    intent = {"conditions": [_c("hobbyInterest", {"hobby": "Chess"}, preset="love")]}
    steps = await _trace_of("how many members love Chess", LLMMatcher(_SlowModel(intent)), subscriber=False)
    member = _matches(steps)["member"]
    assert (member["status"], member["matcher"], member["modelCalled"]) == ("success", "llm", True)
    assert [s["segment"] for s in member["segments"]] == ["hobbyInterest"]
    assert member["confidenceCap"] == pytest.approx(0.9)


async def test_a_declined_entity_carries_its_reason_and_no_segments() -> None:
    steps = await _trace_of("how many members love Chess", SpacyMatcher())
    person = _matches(steps)["person"]
    assert person["status"] == "declined" and "chess" in person["reason"]
    assert "segments" not in person and "confidenceCap" not in person
