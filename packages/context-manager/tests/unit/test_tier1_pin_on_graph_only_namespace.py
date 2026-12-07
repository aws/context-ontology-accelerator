# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A Tier-1 pin on a graph-only namespace.

Contract (orchestrator.py):
- _resolve_source_gating: a pin skips nothing but keeps the backends for routing.
- _run_graph_tier1: graph Tier 1 runs on an RDF_SPARQL backend for the automatic path or a Tier-1 pin.
- _run_tier1 / TierGating.has_sql_backend: the SQL Tier-1 steps need a SQL backend; an unknown
  composition (None) keeps the SQL default.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.exceptions import NoResultError
from coa_serve.models import InvokeRequest

from tests.unit.test_orchestrator import _backend_registry, _make_orchestrator

GRAPH = StructuredBackend.RDF_SPARQL
PIN_T1 = {"tierOverride": 1}


def _graph_tier1(response=None, declined=None):
    from coa_serve.tier1.graph.route import GraphOutcome

    fake = MagicMock()
    fake.resolve = AsyncMock(return_value=GraphOutcome(response=response, declined=declined))
    return fake


def _graph_only(graph_tier1):
    orch, parts = _make_orchestrator(metric_found=True, sources_registry=_backend_registry(GRAPH), return_parts=True)
    orch._graph_tier1 = graph_tier1
    return orch, parts


@pytest.mark.unit
class TestTierOnePinOnAGraphOnlyNamespace:
    async def test_the_pin_runs_graph_tier1(self):
        sentinel = MagicMock(name="graph-answer")
        graph = _graph_tier1(response=sentinel)
        orch, parts = _graph_only(graph)
        response = await orch.resolve(InvokeRequest(query="q", namespace="ns-graph", options=PIN_T1))
        graph.resolve.assert_awaited_once()
        assert response is sentinel
        parts["metric_resolver"].match.assert_not_called()

    async def test_a_graph_miss_under_the_pin_runs_no_sql_step_and_reports_no_result(self):
        graph = _graph_tier1()
        orch, parts = _graph_only(graph)
        with pytest.raises(NoResultError):
            await orch.resolve(InvokeRequest(query="q", namespace="ns-graph", options=PIN_T1))
        graph.resolve.assert_awaited_once()
        parts["metric_resolver"].match.assert_not_called()

    async def test_the_pin_keeps_the_graph_backend_in_the_gating(self):
        orch, _ = _graph_only(_graph_tier1())
        gating = await orch._resolve_source_gating("ns-graph", 1, MagicMock())
        assert gating.skip_tier1 is False
        assert gating.structured_backends == {GRAPH}
        assert gating.has_sql_backend is False
