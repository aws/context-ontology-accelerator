# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A call's budget is its channel's: API Gateway's 29 s on REST, the MCP budget on a direct invocation."""

from __future__ import annotations

import pytest
from coa_metrics.api.evaluate_metrics import (
    REST_BUDGET_S,
    _caller_budget_ms,
    _caller_deadline,
    _channel_deadline,
    channel_budget_s,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("surface", "body", "expected"),
    [
        ("handler", '{"entity":"individual","read":"count","timeoutMs":1000}', 1.0),
        ("compile_handler", '{"entity":"individual","read":"count"}', 4.0),
        ("compile_handler", '{"entity":"individual","read":"count","timeoutMs":1000}', 4.0),
    ],
)
def test_admission_uses_only_the_budget_declared_by_the_operation(monkeypatch, surface, body, expected):
    from coa_metrics.api import evaluate_metrics

    observed = []

    async def record_budget(event, namespace, operation, deadline):
        observed.append(deadline.budget_s)
        raise TimeoutError

    monkeypatch.setattr(evaluate_metrics, "_caller_grant", record_budget)
    event = {"pathParameters": {"namespaceId": "ns"}, "headers": {"X-Coa-Query-Budget-Ms": "4000"}, "body": body}
    getattr(evaluate_metrics, surface)(event, None)
    assert observed == [expected]


class _Context:
    def __init__(self, remaining_ms: int) -> None:
        self.remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self) -> int:
        return self.remaining_ms


def test_rest_keeps_the_gateway_s_29_seconds() -> None:
    event = {"requestContext": {"stage": "prod"}}
    assert channel_budget_s(event, _Context(120_000)) == REST_BUDGET_S
    assert channel_budget_s({}, None) == REST_BUDGET_S
    assert _caller_budget_ms(60_000, REST_BUDGET_S) == 29_000


def test_mcp_gets_its_own_budget_within_the_lambda_s_remaining_time(monkeypatch) -> None:
    event = {"requestContext": {"stage": "mcp"}}
    monkeypatch.delenv("METRIC_MCP_BUDGET_S", raising=False)
    assert channel_budget_s(event, _Context(150_000)) == 140.0  # under the function's 150 s timeout
    assert channel_budget_s(event, _Context(120_000)) == 118.0  # the remaining time less the return margin
    assert channel_budget_s(event, _Context(50_000)) == 48.0
    monkeypatch.setenv("METRIC_MCP_BUDGET_S", "60")
    assert channel_budget_s(event, _Context(120_000)) == 60.0
    assert _caller_budget_ms(90_000, 60.0) == 60_000 and _caller_budget_ms(30_000, 60.0) == 30_000
    monkeypatch.setenv("METRIC_MCP_BUDGET_S", "200")  # the deployment sets it; the function's own time still bounds it
    assert channel_budget_s(event, _Context(300_000)) == 200.0
    assert channel_budget_s(event, _Context(150_000)) == 148.0
    monkeypatch.setenv("METRIC_MCP_BUDGET_S", "190")  # a Lambda timeout of 200 s leaves room for a 190 s budget
    assert channel_budget_s(event, _Context(200_000)) == 190.0


def test_without_a_context_the_mcp_budget_alone_bounds_the_call(monkeypatch) -> None:
    monkeypatch.delenv("METRIC_MCP_BUDGET_S", raising=False)
    event = {"requestContext": {"stage": "mcp"}}
    assert channel_budget_s(event, None) == channel_budget_s(event, object()) == 140.0


def test_a_lambda_without_the_return_margin_starts_no_new_work() -> None:
    event = {"requestContext": {"stage": "mcp"}}
    assert channel_budget_s(event, _Context(1_500)) == 0.0
    assert _channel_deadline(event, _Context(1_500)).expired()


def test_a_rest_body_or_header_naming_mcp_is_still_rest() -> None:
    event = {"requestContext": {"stage": "prod"}, "headers": {"stage": "mcp"}, "body": '{"stage": "mcp"}'}
    assert channel_budget_s(event, _Context(120_000)) == REST_BUDGET_S


def test_api_gateway_stage_named_mcp_cannot_claim_a_direct_budget():
    event = {"requestContext": {"stage": "mcp", "apiId": "gateway-api"}}
    assert channel_budget_s(event, _Context(120_000)) == REST_BUDGET_S


def test_caller_timeout_can_only_shorten_the_mcp_budget():
    event = {"requestContext": {"stage": "mcp"}}
    assert _caller_deadline(_channel_deadline(event, _Context(120_000)), {"timeoutMs": 2500}).budget_s == 2.5
    assert _caller_deadline(_channel_deadline(event, _Context(50_000)), {"timeoutMs": 110000}).budget_s == 48.0


def test_rest_budget_uses_deployment_limit_caller_and_lambda(monkeypatch):
    monkeypatch.setenv("QUERY_INTEGRATION_TIMEOUT_S", "60")
    event = {"requestContext": {"stage": "mcp", "apiId": "rest"}}
    assert channel_budget_s(event, _Context(100_000)) == 60
    assert _caller_deadline(_channel_deadline(event, _Context(8000)), {"timeoutMs": 50000}).budget_s == 6
    assert _caller_deadline(_channel_deadline(event, _Context(50000)), {"timeoutMs": 7000}).budget_s == 7
    assert _channel_deadline({**event, "headers": {"X-Coa-Query-Budget-Ms": "2200"}}, None).budget_s == 2.2


@pytest.mark.parametrize(("configured", "expected"), [("120", 120), ("28", 29), ("121", 29), ("60.5", 29), ("bad", 29)])
def test_rest_budget_accepts_only_supported_whole_seconds(monkeypatch, configured, expected):
    monkeypatch.setenv("QUERY_INTEGRATION_TIMEOUT_S", configured)
    assert channel_budget_s({}, None) == expected


def test_gateway_cold_start_spends_channel_caller_and_hop_budgets(monkeypatch):
    import time

    monkeypatch.setenv("QUERY_INTEGRATION_TIMEOUT_S", "60")
    event = {
        "requestContext": {
            "apiId": "rest",
            "requestTimeEpoch": (time.time() - 4) * 1000,
            "authorizer": {"integrationLatency": 1000},
        }
    }
    assert 55.8 < _channel_deadline(event, None).remaining_s() <= 56.0
    assert 3.8 < _caller_deadline(_channel_deadline(event, None), {"timeoutMs": 7000}).remaining_s() <= 4.0
    event["headers"] = {"X-Coa-Query-Budget-Ms": "500"}
    assert _caller_deadline(_channel_deadline(event, None), {"timeoutMs": 1000}).expired()


def test_the_registered_graph_source_ceiling_sits_above_the_direct_budget_and_is_settable(monkeypatch) -> None:
    """The source's own ceiling must not end a count before the call's deadline does (140 s direct)."""
    import importlib

    from coa_metrics.api import graph_contract

    try:
        monkeypatch.delenv("METRIC_GRAPH_SOURCE_TIMEOUT_S", raising=False)
        assert importlib.reload(graph_contract).REGISTERED_TIMEOUT_SECONDS == 145.0
        monkeypatch.setenv("METRIC_GRAPH_SOURCE_TIMEOUT_S", "200")
        assert importlib.reload(graph_contract).REGISTERED_TIMEOUT_SECONDS == 200.0
    finally:
        monkeypatch.delenv("METRIC_GRAPH_SOURCE_TIMEOUT_S", raising=False)
        importlib.reload(graph_contract)
