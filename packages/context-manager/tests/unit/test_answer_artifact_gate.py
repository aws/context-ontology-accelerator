# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Answer paths enforce the schema artifact gates, including graph SPARQL.

The compiled query is returned only when the caller asked for it AND holds the right for the schema it discloses:
SQL needs viewSource, SPARQL needs viewOntology (Orchestrator._resolve_include_sql / _resolve_include_sparql). The
structured EvaluateMetrics call and graph Tier 1 receive both decisions from the orchestrator
(``artifact_gates_for``) instead of reading options.includeDebugInfo themselves. A schema-blind data-analyst on its
own namespace holds neither right, so it never sees either query, even with the option. The demo user
(coa-demo@example.com, platform-admin) holds both, so the demo trace still shows the SPARQL.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from coa_common.constants import StructuredBackend
from coa_serve import structured_request
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import Orchestrator, TierGating
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall
from coa_serve.trace import TraceCollector

from .test_orchestrator import _make_orchestrator

pytestmark = pytest.mark.unit

API = "https://api.example.test/prod/"
REPLIES = json.loads((Path(__file__).parents[1] / "fixtures/structured_request/route_replies.json").read_text())[
    "replies"
]
TOKEN = "Bearer eyJ.caller.token"
NAMESPACE = "55b0d5f3-72aa-4c02-850f-901ccb2140b0"
DEMO_USER = {"userId": "coa-demo@example.com", "email": "coa-demo@example.com", "globalRoles": ["platform-admin"]}
NO_RIGHTS = {"userId": "u", "resourceRoles": [{"role": "data-analyst", "resourceUID": "another-namespace"}]}
ANALYST = {"userId": "u", "resourceRoles": [{"role": "data-analyst", "resourceUID": NAMESPACE}]}
OWNER = {"userId": "u", "resourceRoles": [{"role": "namespace-owner", "resourceUID": NAMESPACE}]}


async def _resolve(name: str, *, options: dict | None = None, **kwargs):
    route_body = REPLIES[name]["body"]
    client = structured_request.EvaluateMetricsClient(
        API, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=route_body))
    )
    request = InvokeRequest(
        query="How many households have a YouTube affinity above 0.8?",
        namespace=NAMESPACE,
        profile=DEMO_USER,
        options=options or {"mode": "standard"},
    )
    response = await structured_request.resolve(
        client, request, REPLIES[name]["call"], TOKEN, TraceCollector(), **kwargs
    )
    return response.result


async def test_a_graph_answer_withholds_its_sparql_unless_the_gate_allows():
    result = await _resolve("graph_single")
    assert result.sparql_generated is None and result.query_used is None


async def test_a_graph_answer_shows_its_sparql_when_the_ontology_gate_allows():
    result = await _resolve("graph_single", include_sparql=True)
    assert result.sparql_generated == REPLIES["graph_single"]["body"]["query"]


async def test_the_sql_gate_alone_does_not_show_a_graph_answers_sparql():
    result = await _resolve("graph_single", include_sql=True)
    assert result.sparql_generated is None and result.query_used is None


async def test_the_sparql_gate_alone_does_not_show_an_sql_answers_query():
    result = await _resolve("sql_single", include_sparql=True)
    assert result.query_used is None and result.sparql_generated is None


async def test_an_sql_answer_shows_its_query_when_the_source_gate_allows():
    result = await _resolve("sql_single", include_sql=True)
    assert result.query_used == REPLIES["sql_single"]["body"]["query"]


@pytest.mark.parametrize("name", ["graph_single", "sql_single"])
async def test_a_withheld_query_is_still_recorded_for_the_scrub(name: str):
    """The response scrub collects identifiers from the ungated artifact, so a withheld query must still be held."""
    result = await _resolve(name)
    assert (result.raw_query_used or result.raw_sparql) == REPLIES[name]["body"]["query"]


async def test_the_option_alone_does_not_show_a_query():
    result = await _resolve("sql_single", options={"mode": "standard", "includeDebugInfo": True})
    assert result.query_used is None and result.sparql_generated is None


def _orchestrator_with_real_cedar() -> Orchestrator:
    orch = _make_orchestrator()
    orch._firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
    return orch


def _gates(profile: dict) -> tuple[bool, bool]:
    request = InvokeRequest(query="q", namespace=NAMESPACE, profile=profile, options={"includeDebugInfo": True})
    return _orchestrator_with_real_cedar().artifact_gates_for(request)


@pytest.mark.parametrize(
    ("profile", "expected"),
    [(DEMO_USER, (True, True)), (OWNER, (True, True)), (ANALYST, (False, False)), (NO_RIGHTS, (False, False))],
    ids=["demo-user", "namespace-owner", "data-analyst-own-namespace", "other-namespace"],
)
def test_the_gates_follow_view_source_and_view_ontology(profile: dict, expected: tuple[bool, bool]):
    assert _gates(profile) == expected


def test_the_option_is_required_even_for_a_schema_visible_role():
    request = InvokeRequest(query="q", namespace=NAMESPACE, profile=OWNER, options={"mode": "standard"})
    assert _orchestrator_with_real_cedar().artifact_gates_for(request) == (False, False)


@pytest.mark.parametrize(
    ("profile", "expected"),
    [(DEMO_USER, (True, True)), (ANALYST, (False, False)), (NO_RIGHTS, (False, False))],
    ids=["demo-user", "data-analyst-own-namespace", "other-namespace"],
)
async def test_graph_tier1_receives_the_orchestrators_decision(profile: dict, expected: tuple[bool, bool]):
    orch = _orchestrator_with_real_cedar()
    graph = MagicMock()
    graph.resolve = AsyncMock(return_value=MagicMock(response=None))
    orch._graph_tier1 = graph
    request = InvokeRequest(query="q", namespace=NAMESPACE, profile=profile, options={"includeDebugInfo": True})
    gating = TierGating(structured_backends=frozenset({StructuredBackend.RDF_SPARQL}))
    await orch._run_graph_tier1(request, gating, None, 1, TraceCollector(), TOKEN, None)
    kwargs = graph.resolve.await_args.kwargs
    assert (kwargs.get("include_sql"), kwargs.get("include_sparql")) == expected
    assert "include_debug_info" not in kwargs
