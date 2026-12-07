# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""list_metrics is authorized as REST authorizes ``GET /namespaces/{ns}/metrics``.

REST maps that route to ``("readMetric", "Metric")`` with the namespace id as the resource id and
``resource.namespace``; the MCP tool must ask Cedar the same question, so a role that may read metrics over
REST may list them over MCP, and one that may only view the namespace may not. These tests evaluate real
Cedar policies (the seed roles, and inline roles) rather than a mocked decision.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_authorization.policy_evaluator import load_seed_policy
from coa_mcp import server
from coa_mcp.auth.claims import CallerIdentity
from coa_mcp.auth.grant_resolver import (
    TOOL_CEDAR_ACTION,
    TOOL_CEDAR_RESOURCE_TYPE,
    GrantResolutionError,
    resolve_grant,
)
from coa_serve.role_resolver import ResolvedProfile as ServeProfile

_NS = "sales"

# Role id (as stored in the Roles table) -> seed policy file.
_SEED_ROLE_FILES = {
    "default": "default",
    "data-analyst": "namespace_data_analyst",
    "data-steward": "namespace_data_steward",
    "namespace-owner": "namespace_owner",
    "namespace-maintainer": "namespace_maintainer",
    "platform-admin": "global_admin",
    "platform-viewer": "global_viewer",
}

_READ_METRIC_ONLY = """
permit (principal, action == SCL::Action::"readMetric", resource)
when { principal.resourceRoles.contains({"role": "metric-reader", "resourceUID": resource.namespace}) };
"""

_VIEW_NAMESPACE_ONLY = """
permit (principal, action == SCL::Action::"viewNamespace", resource)
when { principal.resourceRoles.contains({"role": "namespace-viewer", "resourceUID": resource.id}) };
"""

_INLINE_ROLES = {"metric-reader": _READ_METRIC_ONLY, "namespace-viewer": _VIEW_NAMESPACE_ONLY}


def _policies_for(role_ids, **_kwargs) -> str:
    texts = []
    for role in sorted(role_ids):
        if role in _INLINE_ROLES:
            texts.append(_INLINE_ROLES[role])
        elif role in _SEED_ROLE_FILES:
            texts.append(load_seed_policy(_SEED_ROLE_FILES[role]))
    return "\n".join(texts)


def _caller() -> CallerIdentity:
    return CallerIdentity(user_id="alice", agent_id=None, namespaces=[_NS], roles=[], raw_claims={})


def _profile(*, global_roles: list[str] | None = None, resource_role: str | None = None) -> ServeProfile:
    return ServeProfile(
        user_id="alice",
        groups=[],
        global_roles=global_roles or [],
        resource_roles=[{"role": resource_role, "resourceUID": _NS}] if resource_role else [],
    )


async def _list_metrics_grant(profile: ServeProfile, *, action: str, resource_type: str):
    with (
        patch("coa_mcp.auth.grant_resolver._ROLES_TABLE", "test-roles-table"),
        patch("coa_serve.role_resolver.resolve_profile", return_value=profile),
        patch("coa_authorization.policy_loader.load_policies_for_roles", side_effect=_policies_for),
    ):
        return await resolve_grant(_caller(), _NS, cedar_action=action, cedar_resource_type=resource_type)


async def _list(profile: ServeProfile):
    return await _list_metrics_grant(
        profile,
        action=TOOL_CEDAR_ACTION["list_metrics"],
        resource_type=TOOL_CEDAR_RESOURCE_TYPE["list_metrics"],
    )


_SEED_ROLES_THAT_LIST = [
    pytest.param(_profile(resource_role="data-analyst"), id="namespace_data_analyst"),
    pytest.param(_profile(resource_role="data-steward"), id="namespace_data_steward"),
    pytest.param(_profile(global_roles=["platform-viewer"]), id="global_viewer"),
    pytest.param(_profile(resource_role="namespace-owner"), id="namespace_owner"),
    pytest.param(_profile(resource_role="namespace-maintainer"), id="namespace_maintainer"),
    pytest.param(_profile(global_roles=["platform-admin"]), id="global_admin"),
]


@pytest.mark.unit
class TestListMetricsAuthorization:
    def test_list_metrics_maps_to_rest_read_metric_on_metric(self):
        assert TOOL_CEDAR_ACTION["list_metrics"] == "readMetric"
        assert TOOL_CEDAR_RESOURCE_TYPE["list_metrics"] == "Metric"

    @pytest.mark.asyncio
    async def test_read_metric_without_view_namespace_can_list(self):
        profile = await _list(_profile(resource_role="metric-reader"))
        assert profile.namespace == _NS

    @pytest.mark.asyncio
    async def test_view_namespace_without_read_metric_is_refused(self):
        with pytest.raises(GrantResolutionError, match="Cedar policy denied action 'readMetric'"):
            await _list(_profile(resource_role="namespace-viewer"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("profile", _SEED_ROLES_THAT_LIST)
    async def test_seed_role_that_could_list_before_still_can(self, profile):
        before = await _list_metrics_grant(profile, action="viewNamespace", resource_type="Namespace")
        after = await _list(profile)
        assert before.namespace == after.namespace == _NS

    @pytest.mark.asyncio
    @pytest.mark.parametrize("profile", _SEED_ROLES_THAT_LIST)
    async def test_schema_rights_unchanged_by_the_list_action(self, profile):
        """viewSource/viewOntology are still decided on the Namespace, whatever the tool's action."""
        before = await _list_metrics_grant(profile, action="viewNamespace", resource_type="Namespace")
        after = await _list(profile)
        assert after.schema_visibility == before.schema_visibility

    @pytest.mark.asyncio
    async def test_default_role_alone_cannot_list(self):
        with pytest.raises(GrantResolutionError):
            await _list(_profile(global_roles=["some-unknown-role"]))

    @pytest.mark.asyncio
    async def test_cedar_sees_the_rest_metric_collection_resource(self):
        with patch("coa_mcp.auth.grant_resolver.cedar_evaluate") as evaluate:
            evaluate.return_value.allowed = True
            await _list(_profile(resource_role="data-analyst"))
        gate = evaluate.call_args_list[0].kwargs
        assert (gate["action"], gate["resource_type"], gate["resource_id"]) == ("readMetric", "Metric", _NS)
        assert gate["resource_attrs"] == {"namespace": _NS}
        schema_checks = [c.kwargs["resource_type"] for c in evaluate.call_args_list[1:]]
        assert schema_checks == ["Namespace", "Namespace"]


@pytest.mark.unit
class TestListMetricsToolAuthorizes:
    @pytest.mark.asyncio
    async def test_tool_resolves_with_read_metric_on_metric(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)
        monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
        monkeypatch.setattr(server, "_extract_bearer_token", lambda ctx: "tok")
        seen: dict = {}

        async def fake_resolve(namespace_id, ctx, **kwargs):
            seen.update(kwargs)
            caller = CallerIdentity(user_id="u", agent_id=None, namespaces=[namespace_id], roles=[], raw_claims={})
            return caller, {"userId": "u", "globalRoles": [], "resourceRoles": [], "schemaVisibility": {}}

        async def fake_delegate(lc, ns, token, **kwargs):
            return {"metrics": []}

        monkeypatch.setattr(server, "_resolve_caller_and_profile", fake_resolve)
        monkeypatch.setattr(server.discovery, "list_metrics", fake_delegate)
        await server.list_metrics(None, _NS)
        assert seen == {
            "cedar_action": "readMetric",
            "cedar_resource_type": "Metric",
            "require_metric_identity": True,
        }
