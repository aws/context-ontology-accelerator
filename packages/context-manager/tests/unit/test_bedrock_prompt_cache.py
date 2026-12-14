# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Prompt-cache points on Converse requests: where they go, and the fallback when a model rejects them."""

from __future__ import annotations

import pytest
from botocore.exceptions import ClientError
from coa_serve.clients import bedrock

pytestmark = pytest.mark.unit


def _request():
    return {
        "modelId": "m1",
        "system": [{"text": "fixed instruction"}],
        "messages": [{"role": "user", "content": [{"text": "context"}, {"guardContent": {"text": {"text": "q"}}}]}],
    }


def test_system_only_puts_one_cache_point_after_the_instruction():
    r = _request()
    bedrock._add_cache_points(r, prompt=False)
    assert r["system"][-1] == bedrock._CACHE_POINT
    assert all("cachePoint" not in b for b in r["messages"][0]["content"])


def test_prompt_caching_never_caches_the_guarded_question():
    r = _request()
    bedrock._add_cache_points(r, prompt=True)
    content = r["messages"][0]["content"]
    assert content[1] == bedrock._CACHE_POINT
    assert "guardContent" in content[2]


def test_a_model_that_rejects_cache_points_is_retried_without_them(monkeypatch):
    monkeypatch.setattr(bedrock, "_MODELS_REJECTING_CACHE", set())
    calls = []

    def call(**request):
        calls.append(request)
        if bedrock._has_cache_points(request):
            raise ClientError(
                {"Error": {"Code": "ValidationException", "Message": "cachePoint is not supported"}}, "Converse"
            )
        return {"ok": True}

    r = _request()
    bedrock._add_cache_points(r, prompt=True)
    assert bedrock.BedrockLLMClient._call_with_effort_fallback(call, r) == {"ok": True}
    assert len(calls) == 2 and not bedrock._has_cache_points(calls[1])
    assert "m1" in bedrock._MODELS_REJECTING_CACHE


def test_top_p_is_sent_unless_the_model_rejects_it(monkeypatch):
    monkeypatch.setattr(bedrock, "_MODELS_REJECTING_TOP_P", set())
    client = bedrock.BedrockLLMClient(model_id="m1", region="us-east-1")
    assert client._build_converse_request("p", top_p=0)["inferenceConfig"]["topP"] == 0
    assert "topP" not in client._build_converse_request("p")["inferenceConfig"]
    bedrock._MODELS_REJECTING_TOP_P.add("m1")
    assert "topP" not in client._build_converse_request("p", top_p=0)["inferenceConfig"]


def test_a_model_that_rejects_top_p_is_retried_without_it_and_remembered(monkeypatch):
    monkeypatch.setattr(bedrock, "_MODELS_REJECTING_TOP_P", set())
    calls = []

    def call(**request):
        calls.append(dict(request["inferenceConfig"]))
        if "topP" in request["inferenceConfig"]:
            raise ClientError(
                {"Error": {"Code": "ValidationException", "Message": "`top_p` is deprecated for this model."}},
                "Converse",
            )
        return {"ok": True}

    r = {"modelId": "m1", "messages": [], "inferenceConfig": {"maxTokens": 8, "topP": 0}}
    assert bedrock.BedrockLLMClient._call_with_effort_fallback(call, r) == {"ok": True}
    assert calls == [{"maxTokens": 8, "topP": 0}, {"maxTokens": 8}]
    assert "m1" in bedrock._MODELS_REJECTING_TOP_P
