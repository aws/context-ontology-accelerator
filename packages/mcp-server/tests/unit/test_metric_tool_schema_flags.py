# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every metric tool hands the metric service the caller's schema rights, as list_metrics does.

The metric service withholds a metric's SQL, source table and fragment, and a compiled statement, unless
``canViewSource`` / ``canViewOntology`` are ``"true"``, and it reads a context carrying neither flag as full
visibility. So each tool must send both flags, from the decisions ``resolve_grant`` cached: a data-analyst sends
``"false"`` for both and sees what REST shows them, a data-steward or namespace-owner ``"true"``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch

import pytest
from coa_mcp import server
from coa_mcp.auth import grant_resolver
from coa_mcp.auth.grant_resolver import TOOL_CEDAR_ACTION, TOOL_CEDAR_RESOURCE_TYPE, resolve_grant
from mcp.types import CallToolResult

from .test_metric_tools import DEFINITION, SEED, _caller, _dynamodb, _profile

pytestmark = pytest.mark.unit

Tool = Callable[[], Awaitable[CallToolResult]]

TOOLS: dict[str, tuple[str, Tool]] = {
    "get_metric": ("get_metric", lambda: server.get_metric(None, "sales", "revenue")),
    "create_metric": ("create_metric", lambda: server.create_metric(None, "sales", **DEFINITION)),
    "update_metric": ("update_metric", lambda: server.update_metric(None, "sales", **DEFINITION)),
    "validate_metric": ("validate_metric", lambda: server.validate_metric(None, "sales", **DEFINITION)),
    "compile_metrics": ("compile_metrics", lambda: server.compile_metrics(None, "sales", "customer", ["revenue"])),
}
READ_TOOLS = ("get_metric", "compile_metrics")
ROLE_POLICIES = {
    "data-analyst": "namespace_data_analyst.cedar",
    "data-steward": "namespace_data_steward.cedar",
    "namespace-owner": "namespace_owner.cedar",
}


def _forwarded(monkeypatch: pytest.MonkeyPatch, tool: str, profile: dict[str, Any]) -> dict[str, str]:
    """The authorizer context ``tool`` hands the metric service for a caller resolved to ``profile``."""
    monkeypatch.setattr(server.config, "auth_enabled", True)
    monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
    monkeypatch.setattr(server, "_extract_bearer_token", lambda ctx: "tok")

    async def resolved(namespace_id: str, ctx: Any, **_: Any) -> tuple[Any, dict[str, Any]]:
        return _caller(), profile

    captured: dict[str, Any] = {}

    async def metric_service(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured["ctx"] = kwargs["authorizer_context"]
        return {"status": "ok"}

    monkeypatch.setattr(server, "_resolve_caller_and_profile", resolved)
    monkeypatch.setattr(server.metric_tools, TOOLS[tool][0], metric_service)
    asyncio.run(TOOLS[tool][1]())
    return captured["ctx"]


@pytest.mark.parametrize(
    ("visibility", "expected"),
    [
        ({}, ("false", "false")),
        ({"viewSource": True, "viewOntology": True}, ("true", "true")),
        ({"viewSource": True, "viewOntology": False}, ("true", "false")),
        ({"viewSource": False, "viewOntology": True}, ("false", "true")),
    ],
    ids=["schema-blind", "both", "source-only", "ontology-only"],
)
@pytest.mark.parametrize("tool", list(TOOLS))
def test_every_metric_tool_forwards_the_callers_schema_flags(
    monkeypatch: pytest.MonkeyPatch, tool: str, visibility: dict[str, bool], expected: tuple[str, str]
) -> None:
    profile = {"userId": "alice", "globalRoles": [], "resourceRoles": [], "schemaVisibility": visibility}
    ctx = _forwarded(monkeypatch, tool, profile)
    assert (ctx.get("canViewSource"), ctx.get("canViewOntology")) == expected
    assert ctx["principalId"] == "alice"


def _seed_policies(role: str) -> Callable[..., str]:
    def load(**_: object) -> str:
        return "\n".join((SEED / name).read_text() for name in ("default.cedar", ROLE_POLICIES[role]))

    return load


async def _grant(tool: str, role: str) -> dict[str, Any]:
    """``resolve_grant`` for ``role`` on the real seed Cedar policies, as the server's profile."""
    with (
        patch.object(grant_resolver, "_ROLES_TABLE", "roles"),
        patch.dict("os.environ", {"NAMESPACES_TABLE_NAME": "namespaces"}),
        patch("coa_serve.role_resolver.resolve_profile", return_value=_profile(role)),
        patch("coa_authorization.policy_loader.load_policies_for_roles", _seed_policies(role)),
        patch("boto3.client", return_value=_dynamodb("ACTIVE")),
    ):
        grant = await resolve_grant(
            _caller(), "sales", cedar_action=TOOL_CEDAR_ACTION[tool], cedar_resource_type=TOOL_CEDAR_RESOURCE_TYPE[tool]
        )
    return grant.to_profile_dict()


@pytest.mark.parametrize(
    ("role", "expected"),
    [("data-analyst", ("false", "false")), ("data-steward", ("true", "true")), ("namespace-owner", ("true", "true"))],
)
@pytest.mark.parametrize("tool", READ_TOOLS)
def test_a_read_tool_withholds_schema_from_a_data_analyst_on_the_seed_policies(
    monkeypatch: pytest.MonkeyPatch, tool: str, role: str, expected: tuple[str, str]
) -> None:
    profile = asyncio.run(_grant(tool, role))
    ctx = _forwarded(monkeypatch, tool, profile)
    assert (ctx.get("canViewSource"), ctx.get("canViewOntology")) == expected
