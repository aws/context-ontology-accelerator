# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Answers from the metric engine (graph Tier 1, structured requests) are not validated.

Their rows are metric values keyed by metric and segment names, which do not map
to the published shapes. The answer records a ``path_not_validated`` skip, and
blocking mode withholds it instead of passing unverified rows.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.constants import StructuredBackend
from coa_serve import main as serve_main
from coa_serve import structured_request
from coa_serve.models import ConfidenceScore, InvokeRequest, InvokeResponse, QueryResult
from coa_serve.tier1.graph.route import GraphOutcome
from coa_serve.trace import TraceCollector

from .graph_tier1_fakes import TOKEN
from .test_orchestrator_graph_tier1 import _graph, _orchestrator

pytestmark = pytest.mark.unit

_ROWS = [{"region": "us", "revenue": 120}, {"region": "eu", "revenue": 80}]


def _answer() -> InvokeResponse:
    return InvokeResponse(
        result=QueryResult(
            tier=1,
            confidence=ConfidenceScore(score=1.0, rationale="graph"),
            result_rows=[dict(r) for r in _ROWS],
            synthesized_answer="revenue by region: 2 groups.",
            trace=[],
        )
    )


def _steps(response: InvokeResponse, name: str) -> list:
    return [s for s in response.result.trace if s.step == name]


def _graph_orchestrator(*, validator=True, **shacl):
    orch, _parts = _orchestrator(StructuredBackend.RDF_SPARQL, graph=_graph(GraphOutcome(response=_answer())))
    orch._shacl_validator = MagicMock() if validator else None
    for key, value in shacl.items():
        setattr(orch, f"_shacl_{key}", value)
    return orch


async def test_a_graph_tier1_answer_records_that_it_was_not_validated():
    orch = _graph_orchestrator()
    response = await orch.resolve(InvokeRequest(query="q", namespace="ns-graph"), authorization=TOKEN)
    (step,) = _steps(response, "shacl_validate")
    assert step.detail["skipReason"] == "path_not_validated"
    assert response.result.result_rows == _ROWS, "informational mode returns the rows"


async def test_a_graph_tier1_answer_is_withheld_under_blocking():
    orch = _graph_orchestrator()
    request = InvokeRequest(query="q", namespace="ns-graph", options={"shaclBlocking": True})
    response = await orch.resolve(request, authorization=TOKEN)
    assert response.result.result_rows == []
    assert "120" not in (response.result.synthesized_answer or "")
    assert "withheld" in response.result.synthesized_answer
    (blocking,) = _steps(response, "shacl_blocking")
    assert blocking.detail["rowsWithheld"] == 2


async def test_the_fail_open_policy_returns_the_graph_answer_under_blocking():
    orch = _graph_orchestrator(block_on_skip=False)
    request = InvokeRequest(query="q", namespace="ns-graph", options={"shaclBlocking": True})
    response = await orch.resolve(request, authorization=TOKEN)
    assert response.result.result_rows == _ROWS


async def test_nothing_changes_without_a_validator():
    orch = _graph_orchestrator(validator=False)
    request = InvokeRequest(query="q", namespace="ns-graph", options={"shaclBlocking": True})
    response = await orch.resolve(request, authorization=TOKEN)
    assert response.result.result_rows == _ROWS
    assert _steps(response, "shacl_validate") == []


async def test_a_structured_request_is_withheld_under_blocking(monkeypatch):
    orch = _graph_orchestrator()
    monkeypatch.setattr(serve_main, "_orchestrator", orch)
    monkeypatch.setattr(serve_main, "_structured_client", MagicMock())

    async def _resolve(client, request, call, authorization, trace, budget, **kwargs):
        return _answer()

    monkeypatch.setattr(structured_request, "resolve", AsyncMock(side_effect=_resolve))
    monkeypatch.setattr(structured_request, "bearer", lambda context: TOKEN)
    resolver = serve_main._structured_resolver({"entity": "Sale"}, context=None)
    trace = TraceCollector()
    request = InvokeRequest(query="q", namespace="ns-graph", options={"shaclBlocking": True})
    response = await resolver(request, trace=trace)
    assert response.result.result_rows == []
    assert [s.detail["skipReason"] for s in _steps(response, "shacl_validate")] == ["path_not_validated"]


async def test_a_graph_tier1_answer_is_kept_under_blocking_when_the_namespace_has_no_rules():
    orch = _graph_orchestrator()
    orch._shacl_validator.has_shapes.return_value = False
    request = InvokeRequest(query="q", namespace="ns-graph", options={"shaclBlocking": True})
    response = await orch.resolve(request, authorization=TOKEN)
    assert response.result.result_rows == _ROWS
    (step,) = _steps(response, "shacl_validate")
    assert step.detail["skipReason"] == "no_shapes"
    assert _steps(response, "shacl_blocking") == []


async def test_an_unreadable_rules_probe_still_withholds_under_blocking():
    orch = _graph_orchestrator()
    orch._shacl_validator.has_shapes.side_effect = RuntimeError("s3 down")
    request = InvokeRequest(query="q", namespace="ns-graph", options={"shaclBlocking": True})
    response = await orch.resolve(request, authorization=TOKEN)
    assert response.result.result_rows == []
