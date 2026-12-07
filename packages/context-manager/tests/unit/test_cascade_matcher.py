# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The cascade matcher mode: deterministic first, the LLM only on a non-final decline."""

from __future__ import annotations

import json

import pytest
from coa_serve.clients.base import ConverseResult
from coa_serve.tier1.matcher import MatchDecline, get_matcher
from coa_serve.tier1.matcher.cascade import CascadeMatcher
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.value_index import build_resolver
from structlog.testing import capture_logs

from tests.unit.test_matcher_value_negator import _PLAN_VALUES, _planned_defs

pytestmark = pytest.mark.unit

_SPACE = MemberSpace(source_table="members", member_key="m.id", subject=("members",))
_LISTENS = FragmentMetric(
    name="listens_to",
    joins=(Join("plays", "p", (JoinOn("p.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("p.genre", Op.EQ, param="genre"),),
    parameters={"genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre")},
)
_DEFS = [MetricDefinition(metric_id="listens_to", name="listens_to", synonyms=["listen to", "listens to"],
                          fragment=_LISTENS, member_space=_SPACE)]  # fmt: skip
_VALUES = build_resolver({"genre": {"jazz", "rock"}})


class _Stub:
    """A matcher mode that returns a fixed result and counts its calls."""

    def __init__(self, result) -> None:
        self.result, self.calls = result, 0

    async def match(self, question, definitions, values, language):
        self.calls += 1
        return self.result


def _call(by: str) -> ResolvedCall:
    return ResolvedCall(space=_SPACE, conditions=(), matched_by=by)


@pytest.mark.parametrize(
    "first,falls_back",
    [
        pytest.param(_call("spacy"), False, id="deterministic-answer"),
        pytest.param(MatchDecline("unrecognised term 'x'"), True, id="wording-decline"),
        pytest.param(MatchDecline("unsupported term 'or'", final=True), False, id="final-decline"),
    ],
)
async def test_only_a_non_final_decline_calls_the_fallback(first, falls_back: bool) -> None:
    fallback = _Stub(_call("llm"))
    r = await CascadeMatcher(_Stub(first), fallback).match("q", _DEFS, _VALUES, "en")
    assert r is (fallback.result if falls_back else first)
    assert fallback.calls == int(falls_back)


async def test_when_both_decline_the_recognised_metrics_of_both_are_kept() -> None:
    first = MatchDecline("unrecognised term 'x'", metrics=("a",))
    second = MatchDecline("model declined", metrics=("b", "a"))
    r = await CascadeMatcher(_Stub(first), _Stub(second)).match("q", _DEFS, _VALUES, "en")
    assert isinstance(r, MatchDecline) and r.metrics == ("b", "a") and "unrecognised term" in r.reason


class _Failing:
    async def match(self, question, definitions, values, language):
        raise TimeoutError("bedrock")


async def test_a_failed_model_call_keeps_the_deterministic_decline() -> None:
    first = MatchDecline("unrecognised term 'x'", metrics=("a",))
    r = await CascadeMatcher(_Stub(first), _Failing()).match("q", _DEFS, _VALUES, "en")
    assert r is first


async def test_a_failed_fallback_is_logged_with_its_matcher_and_where_it_raised_not_its_message() -> None:
    first = MatchDecline("unrecognised term 'x'", metrics=("a",))
    with capture_logs() as logs:
        await CascadeMatcher(_Stub(first), _Failing()).match("q", _DEFS, _VALUES, "en")
    (entry,) = [e for e in logs if e["event"] == "tier1_matcher_fallback_error"]
    assert entry["matcher"] == "_Failing" and entry["error"] == "TimeoutError"
    assert entry["raised_at"].startswith("test_cascade_matcher:")
    assert "bedrock" not in str(entry)


@pytest.mark.parametrize(
    "question,final",
    [
        ("members who listen to jazz or rock", True),  # OR: a shape Tier 1 refuses whoever reads it
        ("members who listen to smooth jazz grooves", False),  # wording: the model may read it
    ],
)
async def test_spacy_marks_shape_refusals_final_and_wording_declines_not(question: str, final: bool) -> None:
    r = await SpacyMatcher().match(question, _DEFS, _VALUES, "en")
    assert isinstance(r, MatchDecline) and r.final is final, r


async def test_spacy_records_itself_on_its_calls() -> None:
    r = await SpacyMatcher().match("members who listen to jazz", _DEFS, _VALUES, "en")
    assert isinstance(r, ResolvedCall) and r.matched_by == "spacy"


class _LLM:
    """An ``LLMClient`` returning one canned intent and counting its calls."""

    def __init__(self, intent: dict) -> None:
        self.intent, self.calls = intent, 0

    async def converse(self, prompt: str, **kw) -> ConverseResult:
        self.calls += 1
        return ConverseResult(text=json.dumps(self.intent))


async def test_factory_cascade_falls_back_to_the_real_llm_mode() -> None:
    llm = _LLM({"conditions": [{"metric": "listens_to", "params": {"genre": "jazz"}}]})
    matcher = get_matcher("cascade", llm=llm)
    r = await matcher.match("members who are fans of jazz", _DEFS, _VALUES, "en")
    assert isinstance(r, ResolvedCall) and r.matched_by == "llm" and llm.calls == 1
    r = await matcher.match("members who listen to jazz", _DEFS, _VALUES, "en")
    assert isinstance(r, ResolvedCall) and r.matched_by == "spacy" and llm.calls == 1  # no second model call


def test_factory_cascade_needs_an_llm_client() -> None:
    with pytest.raises(ValueError, match="cascade"):
        get_matcher("cascade")


async def test_a_plain_numeric_wording_decline_still_allows_the_fallback() -> None:

    fallback = _Stub(MatchDecline("model declined"))
    result = await CascadeMatcher(SpacyMatcher(), fallback).match(
        "households with 2 people that use Netflix", _planned_defs(), build_resolver(_PLAN_VALUES), "en"
    )
    assert isinstance(result, MatchDecline) and not result.final
    assert fallback.calls == 1


async def test_an_existing_final_group_refusal_keeps_its_named_reason() -> None:
    question = "members who listen to not (jazz or rock)"
    fallback = _Stub(_call("llm"))
    result = await CascadeMatcher(SpacyMatcher(), fallback).match(question, _DEFS, _VALUES, "en")
    assert isinstance(result, MatchDecline) and result.final, result
    assert result.reason.startswith("excluded_group_not_served:"), result
    assert fallback.calls == 0


@pytest.mark.parametrize(
    "question",
    [
        "members who (listen to jazz or listen to rock)",
        "members who listen to Top Gun",
    ],
)
async def test_supported_groups_and_stored_ranking_words_still_answer(question: str) -> None:
    fallback = _Stub(MatchDecline("model declined"))
    values = build_resolver({"genre": {"jazz", "rock", "Top Gun"}})
    result = await CascadeMatcher(SpacyMatcher(), fallback).match(question, _DEFS, values, "en")
    assert isinstance(result, ResolvedCall), result
    assert fallback.calls == 0
