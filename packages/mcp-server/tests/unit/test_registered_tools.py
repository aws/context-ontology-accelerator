# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The server registers main's tools and the metric tools, which invoke the metric Lambda directly.

The metric tools that write or delete are registered only with the deploy-time opt-in
(``MCP_METRIC_WRITE_TOOLS_ENABLED=true``). ``list_metrics`` is authorized as its REST route (``readMetric`` on
``Metric``).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from coa_mcp import server
from coa_mcp.config import METRIC_WRITE_TOOLS_ENV, metric_write_tools_on
from mcp.server.fastmcp import FastMCP

from ..served_tools import METRIC_WRITE_TOOLS, READ_TOOLS
from .test_metric_tools import ALL_METRIC_TOOLS

pytestmark = pytest.mark.unit


def _names(app: FastMCP) -> set[str]:
    return {tool.name for tool in asyncio.run(app.list_tools())}


def _served(writes: bool) -> set[str]:
    """The tools a server registers: main's tools, as ``server.mcp`` registers them, and the metric tools."""
    app = FastMCP(name="metric-tools")
    server.register_metric_tools(app, writes=writes)
    return (_names(server.mcp) - set(ALL_METRIC_TOOLS)) | _names(app)


def test_the_server_registers_the_write_tools_only_when_the_deployment_opts_in() -> None:
    """The integ ``tools/list`` check pins these sets; a new or removed tool must update that pin here first."""
    expected = READ_TOOLS | (METRIC_WRITE_TOOLS if metric_write_tools_on() else frozenset())
    assert _names(server.mcp) == expected


@pytest.mark.parametrize(("writes", "served"), [(False, READ_TOOLS), (True, READ_TOOLS | METRIC_WRITE_TOOLS)])
def test_the_opt_in_adds_exactly_the_write_tools(writes: bool, served: frozenset[str]) -> None:
    assert _served(writes) == served


@pytest.mark.parametrize(
    ("value", "on"),
    [(None, False), ("", False), ("false", False), ("off", False), ("ture", False), ("true", True), ("TRUE", True)],
)
def test_the_opt_in_is_read_from_the_runtime_env(monkeypatch: pytest.MonkeyPatch, value: str | None, on: bool) -> None:
    """The MCP stack sets MCP_METRIC_WRITE_TOOLS_ENABLED=true only with mcp_metric_write_tools; a typo is off."""
    if value is None:
        monkeypatch.delenv(METRIC_WRITE_TOOLS_ENV, raising=False)
    else:
        monkeypatch.setenv(METRIC_WRITE_TOOLS_ENV, value)
    assert metric_write_tools_on() is on


def test_the_write_tools_are_the_metric_tools_that_write() -> None:
    assert {tool.__name__ for tool in server.METRIC_WRITE_TOOLS} == METRIC_WRITE_TOOLS
    assert {tool.__name__ for tool in server.METRIC_READ_TOOLS} == set(ALL_METRIC_TOOLS) - METRIC_WRITE_TOOLS


def test_the_startup_log_names_the_tools_registered() -> None:
    assert server.registered_tools(server.mcp) == sorted(_names(server.mcp))


@pytest.mark.parametrize("writes", [False, True])
def test_register_metric_tools_registers_the_metric_tools(writes: bool) -> None:
    app = FastMCP(name="metric-tools")
    server.register_metric_tools(app, writes=writes)
    assert _names(app) == set(ALL_METRIC_TOOLS) - (set() if writes else METRIC_WRITE_TOOLS)


def test_compile_metrics_is_registered_with_its_schema() -> None:
    (tool,) = (t for t in asyncio.run(server.mcp.list_tools()) if t.name == "compile_metrics")
    assert {"namespaceId", "entity"} <= set(tool.inputSchema["required"])


@pytest.mark.asyncio
async def test_list_metrics_is_authorized_as_its_rest_route(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, str]] = []

    async def resolve(
        namespace_id: str,
        ctx: Any,
        cedar_action: str,
        cedar_resource_type: str = "Namespace",
        require_metric_identity: bool = False,
    ) -> Any:
        assert require_metric_identity
        asked.append((cedar_action, cedar_resource_type))
        raise server.GrantResolutionError("stop here")

    monkeypatch.setattr(server, "_resolve_caller_and_profile", resolve)
    result = await server.list_metrics(None, "sales")
    assert result.isError is True
    assert result.structuredContent["result"]["code"] == "NAMESPACE_UNAVAILABLE"
    assert asked == [("readMetric", "Metric")]
