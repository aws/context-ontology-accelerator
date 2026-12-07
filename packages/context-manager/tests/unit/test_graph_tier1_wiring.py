# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SERVE_GRAPH_TIER1 ships graph Tier 1 dark, and serve threads the caller's token to it when on."""

from __future__ import annotations

import ast
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_serve import main, structured_request
from coa_serve.config import graph_tier1_enabled
from coa_serve.models import ConfidenceScore, InvokeResponse, QueryResult
from coa_serve.tier1.graph import GraphTier1

from .graph_tier1_fakes import NAMESPACE, SAMPLES, TOKEN

pytestmark = pytest.mark.unit

ROUTE_URL = "https://abc123def4.execute-api.us-west-2.amazonaws.com/prod/"
CONTEXT = SimpleNamespace(request_headers={"Authorization": TOKEN})
BODY = {"query": SAMPLES[0]["question"], "namespace": NAMESPACE, "requestId": "req-gt1", "stream": False}


@pytest.mark.parametrize("value", ["", "0", "false", "off", "no", "anything"])
def test_the_flag_is_off_unless_explicitly_enabled(monkeypatch, value):
    monkeypatch.setenv("SERVE_GRAPH_TIER1", value)
    assert graph_tier1_enabled() is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " on ", "yes"])
def test_the_flag_accepts_the_truthy_spellings(monkeypatch, value):
    monkeypatch.setenv("SERVE_GRAPH_TIER1", value)
    assert graph_tier1_enabled() is True


class TestBuild:
    def test_flag_off_builds_nothing(self, monkeypatch):
        monkeypatch.delenv("SERVE_GRAPH_TIER1", raising=False)
        monkeypatch.setenv(structured_request.API_URL_ENV, ROUTE_URL)
        assert main._build_graph_tier1(MagicMock()) is None

    def test_flag_on_builds_the_route_on_the_configured_evaluate_metrics_url(self, monkeypatch):
        monkeypatch.setenv("SERVE_GRAPH_TIER1", "true")
        monkeypatch.setenv(structured_request.API_URL_ENV, ROUTE_URL)
        assert isinstance(main._build_graph_tier1(MagicMock()), GraphTier1)

    @pytest.mark.parametrize("url", ["", "http://abc123def4.execute-api.us-west-2.amazonaws.com/prod/"])
    def test_flag_on_without_a_valid_route_url_builds_nothing(self, monkeypatch, url):
        monkeypatch.setenv("SERVE_GRAPH_TIER1", "true")
        monkeypatch.setenv(structured_request.API_URL_ENV, url)
        assert main._build_graph_tier1(MagicMock()) is None

    def test_the_orchestrator_is_given_the_graph_route(self):
        tree = ast.parse(inspect.getsource(main))
        calls = [
            {kw.arg for kw in node.keywords if kw.arg}
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Orchestrator"
        ]
        assert calls and all("graph_tier1" in kwargs for kwargs in calls)


@pytest.fixture
def orchestrator(monkeypatch):
    stub = MagicMock()
    stub.resolve = AsyncMock(
        return_value=InvokeResponse(
            result=QueryResult(tier=1, confidence=ConfidenceScore(score=1.0, rationale="stub"), trace=[])
        )
    )
    monkeypatch.setattr(main, "_orchestrator", stub)
    monkeypatch.setattr(main, "_session_manager", None)
    monkeypatch.setattr(main, "_session_metadata", None)
    monkeypatch.setattr(main, "_sources_registry", None)
    with (
        patch("coa_serve.main._ensure_initialized", new_callable=AsyncMock),
        patch("coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=(None, None)),
    ):
        yield stub


async def _invoke(body: dict) -> list:
    return [event async for event in main.invoke(body, CONTEXT)]


class TestCallerToken:
    async def test_flag_on_passes_the_callers_bearer_to_the_tiers(self, monkeypatch, orchestrator):
        monkeypatch.setenv("SERVE_GRAPH_TIER1", "true")
        await _invoke(dict(BODY))
        assert orchestrator.resolve.await_args.kwargs["authorization"] == TOKEN

    async def test_flag_off_calls_the_tiers_exactly_as_before(self, monkeypatch, orchestrator):
        monkeypatch.delenv("SERVE_GRAPH_TIER1", raising=False)
        await _invoke(dict(BODY))
        assert "authorization" not in orchestrator.resolve.await_args.kwargs
