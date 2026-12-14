# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixed graph segments select the cohort actually named by the question."""

from __future__ import annotations

import pytest
from coa_serve.tier1.governed_route import GovernedCatalogReader, GovernedTier1
from coa_serve.tier1.matcher.cascade import CascadeMatcher
from coa_serve.tier1.matcher.llm import LLMMatcher
from coa_serve.tier1.matcher.spacy import SpacyMatcher

from .metric_route_stub import route_client
from .test_governed_route import API, _ask, _body, _Proposes, _Route, _tier1

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _fixed_segment(name: str, alias: str) -> dict:
    return {
        "segmentId": name,
        "name": name,
        "scope": {"entityId": "customer"},
        "parameters": [{"name": "minScore", "type": "number", "operator": ">", "default": 0.5}],
        "presets": {"love": {"minScore": 0.8}},
        "matching": {"triggers": ["fans of"], "synonyms": [alias]},
        "description": "Includes only qualifying listeners",
        "absence": "no_row_or_edge",
        "body": {
            "sparql": {
                "languageVersion": "1.1",
                "memberVariable": "member",
                "text": f"?member <https://example.test/{name}> ?score . FILTER (?score > ?minScore)",
            }
        },
    }


@pytest.mark.parametrize(
    ("question", "segment", "params"),
    [
        ("how many buyers love reality?", "mo_reality_fans", {"minScore": 0.8}),
        ("give me fans of comedy", "mo_comedy_fans", {}),
        ("count me buyers that are reality fans", "mo_reality_fans", {}),
        ("give me fans of", None, {}),
        ("give me fans of qualifying", None, {}),
        ("how many buyers love drama", None, {}),
    ],
)
async def test_shared_fixed_phrase(question: str, segment: str | None, params: dict) -> None:
    body = _body(False)
    body["segments"] = [_fixed_segment("mo_reality_fans", "reality"), _fixed_segment("mo_comedy_fans", "comedy")]
    route = _Route(body)
    result = await _ask(_tier1(route), question)
    if segment is None:
        assert result.response is None and route.calls == []
    else:
        assert result.response is not None
        assert [(call["entity"], call["segments"]) for call in route.calls] == [
            ("customer", [{"segment": segment, "params": params}])
        ]


async def test_duplicate_fixed_alias_declines_without_evaluation() -> None:
    body = _body(False)
    body["segments"] = [_fixed_segment("early_listeners", "jazz"), _fixed_segment("late_listeners", "jazz")]
    route = _Route(body)
    result = await _ask(_tier1(route), "how many buyers love jazz")
    assert result.response is None and route.calls == []


@pytest.mark.parametrize(("value", "expected"), [("opera", "mo_opera_fans"), ("jazz", "boughtGenre"), ("fusion", None)])
async def test_shared_fixed_and_parameterized_phrase(value: str, expected: str | None) -> None:
    body = _body(False)
    typed = next(s for s in body["segments"] if s["name"] == "boughtGenre")
    typed["matching"] = {"triggers": ["fans of"]}
    typed["parameters"][0]["allowedValues"].append("Fusion")
    body["segments"] = [typed, _fixed_segment("mo_opera_fans", "opera"), _fixed_segment("mo_fusion_fans", "fusion")]
    route = _Route(body)
    await _ask(_tier1(route), f"give me fans of {value}")
    assert [call["segments"][0]["segment"] for call in route.calls] == ([expected] if expected else [])


@pytest.mark.parametrize("value", ["unknown", "fusion"])
async def test_unlicensed_or_ambiguous_value_closes_the_model_fallback(value: str) -> None:
    body = _body(False)
    for segment in body["segments"]:
        segment["parameters"][0]["allowedValues"].append("Fusion")
        if segment["name"] == "boughtGenre":
            segment["matching"] = {"triggers": ["fans of"]}
    body["segments"].append(_fixed_segment("mo_fusion_fans", "fusion"))
    route = _Route(body)
    client = route_client(route, API)
    guess = {"conditions": [{"metric": "mo_fusion_fans", "params": {}}], "read": "members"}
    matcher = CascadeMatcher(SpacyMatcher(), LLMMatcher(_Proposes(guess)))
    await _ask(GovernedTier1(client, GovernedCatalogReader(client), matcher), f"give me fans of {value}")
    assert route.calls == []


@pytest.mark.parametrize(("value", "expected"), [("reality", []), ("comedy", ["mo_comedy_fans"])])
async def test_cold_preview_waits_for_competing_typed_labels(value, expected) -> None:
    from unittest.mock import AsyncMock

    from coa_serve.models import InvokeRequest
    from coa_serve.tier1.graph_values import GraphValueReader
    from coa_serve.trace import TraceCollector

    from .test_governed_route import NS, TOKEN

    body = _body(False)
    typed = next(s for s in body["segments"] if s["name"] == "boughtGenre")
    typed["parameters"] = [{"name": "genre", "type": "entity", "entityClass": "https://example.test/Genre"}]
    typed["matching"] = {"triggers": ["fans of"]}
    body["segments"] = [typed, _fixed_segment("mo_reality_fans", "reality"), _fixed_segment("mo_comedy_fans", "comedy")]
    route = _Route(body)
    client = route_client(route, API)
    labels = AsyncMock(spec=GraphValueReader)
    labels.values.return_value = ({"boughtGenre": (("https://example.test/genre/1", "reality"),)}, True)
    tier1 = GovernedTier1(client, GovernedCatalogReader(client, labels), SpacyMatcher())
    question = f"give me fans of {value}"
    preview = InvokeRequest(query=question, namespace=NS, options={"execute": False})
    outcome = await tier1.resolve(preview, TOKEN, TraceCollector())
    assert outcome.recognised and outcome.response is None
    assert route.calls == []
    labels.values.assert_not_awaited()
    await _ask(tier1, question)
    assert [call["segments"][0]["segment"] for call in route.calls] == expected
    labels.values.assert_awaited_once()
    await tier1.resolve(preview, TOKEN, TraceCollector())
    assert [call["segments"][0]["segment"] for call in route.calls] == expected * 2
