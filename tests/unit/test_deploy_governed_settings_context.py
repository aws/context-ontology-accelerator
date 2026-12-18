# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``deploy.sh`` forwards the governed Tier 1, graph-metric and metric timeout settings as CDK context.

Each ``SCL_*`` variable becomes its context key on both ``cdk synth`` and ``cdk deploy``; the stacks turn the key
into the runtime variable (serve: ``COA_GOVERNED_REFUSAL_POLICY``, ``TIER1_MAX_MEMBERS``,
``TIER1_LLM_MATCH_CONFIDENCE``, ``TIER1_MATCHER_GUARDRAIL``, ``SERVE_TIER1_ROUTE_SECONDS``; metric-service:
``METRIC_GRAPH_*``, ``METRIC_MCP_BUDGET_S``; MCP: ``CM_INVOKE_TIMEOUT_S``). Unset passes nothing, so the stack's own
default applies. The settings live in ``scripts/lib/deploy-context.sh``, which deploy-serve.sh sources too.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.test_deploy_aoss_ocu_context import _context, _deploy

pytestmark = pytest.mark.unit

SETTINGS = {
    "SCL_GOVERNED_REFUSAL_POLICY": ("governed_refusal_policy", "answer"),
    "SCL_TIER1_MAX_MEMBERS": ("tier1_max_members", "5000"),
    "SCL_TIER1_LLM_MATCH_CONFIDENCE": ("tier1_llm_match_confidence", "0.95"),
    "SCL_TIER1_MATCHER_GUARDRAIL": ("tier1_matcher_guardrail", "on"),
    "SCL_SERVE_TIER1_ROUTE_SECONDS": ("serve_tier1_route_seconds", "130"),
    "SCL_METRIC_GRAPH_MAX_MEMBERS": ("metric_graph_max_members", "4000"),
    "SCL_METRIC_GRAPH_ANCHOR_SEGMENTS": ("metric_graph_anchor_segments", "false"),
    "SCL_METRIC_GRAPH_JOIN_ORDER": ("metric_graph_join_order", "false"),
    "SCL_METRIC_GRAPH_FLAT_READS": ("metric_graph_flat_reads", "false"),
    "SCL_METRIC_GRAPH_SIMPLE_READS": ("metric_graph_simple_reads", "false"),
    "SCL_METRIC_API_TIMEOUT_SECONDS": ("metric_api_timeout_s", "150"),
    "SCL_METRIC_API_MEMORY_MB": ("metric_api_memory_mb", "3008"),
    "SCL_METRIC_MCP_BUDGET_SECONDS": ("metric_mcp_budget_s", "140"),
    "SCL_METRIC_GRAPH_SOURCE_TIMEOUT_SECONDS": ("metric_graph_source_timeout_s", "145"),
    "SCL_MCP_CM_INVOKE_TIMEOUT_SECONDS": ("mcp_cm_invoke_timeout_s", "210"),
}
KEYS = tuple(f"{key}=" for key, _ in SETTINGS.values())


def test_deploy_governed_settings_unset_passes_none(tmp_path: Path) -> None:
    for argv in _deploy(tmp_path).values():
        assert [c for c in _context(argv) if c.startswith(KEYS)] == []


@pytest.mark.parametrize("var", sorted(SETTINGS))
def test_deploy_governed_settings_each_reaches_synth_and_deploy(tmp_path: Path, var: str) -> None:
    key, value = SETTINGS[var]
    for argv in _deploy(tmp_path, **{var: value}).values():
        assert [c for c in _context(argv) if c.startswith(KEYS)] == [f"{key}={value}"]
