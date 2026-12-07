# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metric tools: get/create/update/validate_metric and compile_metrics.

Three layers: the tool helpers send the Smithy operation's own method, resource and body to the metric-service
Lambda; the grant resolver authorizes each tool as the REST authorizer authorizes its operation (evaluated here on
the real seed Cedar policies, including the non-ACTIVE namespace guard); the server surfaces a metric-service error
with its status and body.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_mcp import server
from coa_mcp.auth import grant_resolver
from coa_mcp.auth.claims import CallerIdentity
from coa_mcp.auth.grant_resolver import (
    TOOL_CEDAR_ACTION,
    TOOL_CEDAR_RESOURCE_TYPE,
    GrantResolutionError,
    resolve_grant,
)
from coa_mcp.clients.lambda_client import LambdaApiError
from coa_mcp.tools import metrics as metric_tools

METRIC_TOOLS = ("get_metric", "create_metric", "update_metric", "validate_metric", "compile_metrics")
MODEL_TOOLS = (
    "get_metric_catalog",
    "evaluate_metrics",
    "validate_metric_model",
    "import_metric_model",
    "list_segments",
    "get_segment",
    "delete_segment",
    "delete_metric",
)
ALL_METRIC_TOOLS = (*METRIC_TOOLS, *MODEL_TOOLS)
DEFINITION = {
    "name": "revenue",
    "description": "Total revenue",
    "dataSourceId": "warehouse-pg-01",
    "sourceTable": "public.orders",
    "expression": {"dialects": [{"dialect": "POSTGRESQL", "expression": "SELECT SUM(amount) FROM public.orders"}]},
}
SEED = Path(grant_resolver.__file__).resolve().parents[5] / "libs" / "common" / "src" / "coa_authorization" / "seed"


# ── Tool helpers: the Smithy operation on the wire ──────────────────────


@pytest.mark.unit
class TestMetricToolHelpers:
    @pytest.fixture
    def lc(self) -> AsyncMock:
        client = AsyncMock()
        client.invoke_api.return_value = {"ok": True}
        return client

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("call", "method", "resource", "path", "body"),
        [
            (
                lambda lc: metric_tools.get_metric(lc, "ns1", "revenue", "tok"),
                "GET",
                "/namespaces/{namespaceId}/metrics/{name}",
                {"namespaceId": "ns1", "name": "revenue"},
                None,
            ),
            (
                lambda lc: metric_tools.create_metric(lc, "ns1", {**DEFINITION, "unit": None}, "tok"),
                "POST",
                "/namespaces/{namespaceId}/metrics",
                {"namespaceId": "ns1"},
                DEFINITION,
            ),
            (
                lambda lc: metric_tools.update_metric(lc, "ns1", "revenue", {"description": "d", "unit": None}, "tok"),
                "PUT",
                "/namespaces/{namespaceId}/metrics/{name}",
                {"namespaceId": "ns1", "name": "revenue"},
                {"description": "d"},
            ),
            (
                lambda lc: metric_tools.validate_metric(lc, "ns1", DEFINITION, "tok"),
                "POST",
                "/namespaces/{namespaceId}/metrics/validate",
                {"namespaceId": "ns1"},
                DEFINITION,
            ),
            (
                lambda lc: metric_tools.compile_metrics(lc, "ns1", {"entity": "customer", "metrics": None}, "tok"),
                "POST",
                "/namespaces/{namespaceId}/evaluate-metrics/compile",
                {"namespaceId": "ns1"},
                {"entity": "customer"},
            ),
        ],
        ids=METRIC_TOOLS,
    )
    async def test_metric_tool_sends_the_smithy_operation(self, lc, call, method, resource, path, body) -> None:
        with patch.object(metric_tools, "METRIC_SERVICE_LAMBDA", "coa-dev-metric-api"):
            assert await call(lc) == {"ok": True}
        kwargs = lc.invoke_api.call_args.kwargs
        assert kwargs["function_name"] == "coa-dev-metric-api"
        assert (kwargs["method"], kwargs["resource"]) == (method, resource)
        assert kwargs["path_params"] == path and kwargs.get("body") == body
        assert kwargs["bearer_token"] == "tok"

    @pytest.mark.asyncio
    async def test_get_metric_sends_no_view_by_default_and_forwards_one_given(self, lc) -> None:
        """No ``view`` reads any kind (the route's default); a given ``view`` is forwarded as is."""
        with patch.object(metric_tools, "METRIC_SERVICE_LAMBDA", "coa-dev-metric-api"):
            await metric_tools.get_metric(lc, "ns1", "paid_with", "tok")
            assert lc.invoke_api.call_args.kwargs.get("query_params") is None
            await metric_tools.get_metric(lc, "ns1", "revenue", "tok", view="metrics")
            assert lc.invoke_api.call_args.kwargs["query_params"] == {"view": "metrics"}

    @pytest.mark.asyncio
    async def test_update_metric_opts_in_to_a_raw_sql_conversion_only_when_asked(self, lc) -> None:
        """Without the opt-in a PUT over a fragment metric with no fragment is refused 409 kind_mismatch."""
        with patch.object(metric_tools, "METRIC_SERVICE_LAMBDA", "coa-dev-metric-api"):
            await metric_tools.update_metric(lc, "ns1", "paid_with", {"description": "d"}, "tok")
            assert lc.invoke_api.call_args.kwargs.get("query_params") is None
            await metric_tools.update_metric(
                lc, "ns1", "paid_with", {"description": "d"}, "tok", convert_to_raw_sql=True
            )
            assert lc.invoke_api.call_args.kwargs["query_params"] == {"view": "models"}


# ── Authorization: the REST mapping, on the real seed policies ──────────


def _caller() -> CallerIdentity:
    return CallerIdentity(user_id="alice", agent_id="agent", namespaces=[], roles=[], raw_claims={}, email="")


def _profile(role: str):
    from coa_serve.role_resolver import ResolvedProfile as ServeProfile

    return ServeProfile(
        user_id="alice", groups=[], global_roles=[], resource_roles=[{"role": role, "resourceUID": "sales"}]
    )


def _seed_policies(**_: object) -> str:
    names = ("default.cedar", "namespace_data_steward.cedar", "namespace_data_analyst.cedar")
    return "\n".join((SEED / name).read_text() for name in names)


def _dynamodb(status: str | None) -> MagicMock:
    client = MagicMock()
    client.get_item.return_value = {"Item": {"status": {"S": status}}} if status else {}
    return client


async def _authorize(tool: str, role: str, status: str | None = "ACTIVE", dynamodb: MagicMock | None = None):
    dynamodb = dynamodb or _dynamodb(status)
    with (
        patch.object(grant_resolver, "_ROLES_TABLE", "roles"),
        patch.dict("os.environ", {"NAMESPACES_TABLE_NAME": "namespaces"}),
        patch("coa_serve.role_resolver.resolve_profile", return_value=_profile(role)),
        patch("coa_authorization.policy_loader.load_policies_for_roles", _seed_policies),
        patch("boto3.client", return_value=dynamodb),
    ):
        return await resolve_grant(
            _caller(),
            "sales",
            cedar_action=TOOL_CEDAR_ACTION[tool],
            cedar_resource_type=TOOL_CEDAR_RESOURCE_TYPE[tool],
        )


@pytest.mark.unit
class TestMetricToolAuthorization:
    def test_metric_tools_use_the_rest_authorizer_mapping(self) -> None:
        """The REST authorizer's (action, resource type) for each operation (control-plane ``_PATH_MAPPING``)."""
        rest = {
            "get_metric": ("readMetric", "Metric"),  # GET  /metrics/{name}
            "create_metric": ("manageMetric", "Metric"),  # POST /metrics
            "update_metric": ("manageMetric", "Metric"),  # PUT  /metrics/{name}
            "validate_metric": ("manageMetric", "Metric"),  # POST /metrics/validate
            "compile_metrics": ("readMetric", "Metric"),  # POST /evaluate-metrics/compile
        }
        assert {t: (TOOL_CEDAR_ACTION[t], TOOL_CEDAR_RESOURCE_TYPE[t]) for t in METRIC_TOOLS} == rest

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", METRIC_TOOLS)
    async def test_a_data_steward_may_use_every_metric_tool(self, tool: str) -> None:
        assert (await _authorize(tool, "data-steward")).namespace == "sales"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["get_metric", "compile_metrics"])
    async def test_a_data_analyst_may_read_and_compile(self, tool: str) -> None:
        assert (await _authorize(tool, "data-analyst")).namespace == "sales"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["create_metric", "update_metric", "validate_metric"])
    async def test_a_data_analyst_may_not_author_metrics(self, tool: str) -> None:
        with pytest.raises(GrantResolutionError, match="denied"):
            await _authorize(tool, "data-analyst")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["ARCHIVED", "DELETING"])
    @pytest.mark.parametrize("tool", ["create_metric", "update_metric", "validate_metric"])
    async def test_metric_authoring_is_refused_on_a_namespace_that_is_not_active(self, tool: str, status: str) -> None:
        with pytest.raises(GrantResolutionError, match="denied"):
            await _authorize(tool, "data-steward", status)

    @pytest.mark.asyncio
    async def test_reads_never_look_up_the_namespace_status(self) -> None:
        dynamodb = _dynamodb("ARCHIVED")
        await _authorize("compile_metrics", "data-steward", dynamodb=dynamodb)
        dynamodb.get_item.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_mutation_reads_the_status_of_the_namespace_it_targets(self) -> None:
        dynamodb = _dynamodb("ACTIVE")
        await _authorize("create_metric", "data-steward", dynamodb=dynamodb)
        key = dynamodb.get_item.call_args.kwargs["Key"]
        assert key == {"PK": {"S": "NS#sales"}, "SK": {"S": "METADATA"}}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["create_metric", "update_metric", "validate_metric"])
    @pytest.mark.parametrize(
        "response",
        [pytest.param({}, id="no-namespace-record"), pytest.param({"Item": {}}, id="record-without-status")],
    )
    async def test_a_namespace_with_no_status_leaves_the_mutation_to_the_role_policies(
        self, tool: str, response: dict
    ) -> None:
        """As on the REST authorizer: no status means no lifecycle context, so the guard cannot fire and the role
        policies decide; a namespace with no record has nothing to protect and the backend answers 404."""
        dynamodb = MagicMock()
        dynamodb.get_item.return_value = response
        profile = await _authorize(tool, "data-steward", dynamodb=dynamodb)
        assert profile.namespace == "sales"
        dynamodb.get_item.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", [{}, {"Item": {}}], ids=["no-namespace-record", "record-without-status"])
    async def test_a_namespace_with_no_status_still_refuses_a_role_without_the_grant(self, response: dict) -> None:
        dynamodb = MagicMock()
        dynamodb.get_item.return_value = response
        with pytest.raises(GrantResolutionError, match="denied"):
            await _authorize("create_metric", "data-analyst", dynamodb=dynamodb)

    def test_the_status_client_is_built_once(self) -> None:
        dynamodb = _dynamodb("ACTIVE")
        with (
            patch("boto3.client", return_value=dynamodb) as client,
            patch.dict("os.environ", {"NAMESPACES_TABLE_NAME": "namespaces"}),
        ):
            for _ in range(3):
                grant_resolver._namespace_status("sales")
        assert client.call_count == 1 and dynamodb.get_item.call_count == 3

    @pytest.mark.asyncio
    async def test_a_failed_status_read_logs_its_aws_error_code(self) -> None:
        from botocore.exceptions import ClientError

        dynamodb = MagicMock()
        dynamodb.get_item.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetItem"
        )
        with patch.object(grant_resolver.logger, "error") as log, pytest.raises(GrantResolutionError):
            await _authorize("create_metric", "data-steward", dynamodb=dynamodb)
        assert log.call_args.kwargs["error_code"] == "AccessDeniedException"

    @pytest.mark.asyncio
    async def test_a_failed_status_read_denies_the_mutation(self) -> None:
        dynamodb = MagicMock()
        dynamodb.get_item.side_effect = RuntimeError("throttled")
        with pytest.raises(GrantResolutionError, match="Could not read the status"):
            await _authorize("create_metric", "data-steward", dynamodb=dynamodb)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["create_metric", "update_metric", "validate_metric"])
    async def test_a_missing_roles_table_setting_denies_a_mutation(self, tool: str) -> None:
        """Without Cedar there is no role check and no namespace-status guard: a write is refused, as on REST."""
        with (
            patch.object(grant_resolver, "_ROLES_TABLE", ""),
            patch("coa_serve.role_resolver.resolve_profile", return_value=_profile("data-analyst")),
            pytest.raises(GrantResolutionError, match="Authorization is temporarily unavailable"),
        ):
            await resolve_grant(_caller(), "sales", cedar_action=TOOL_CEDAR_ACTION[tool], cedar_resource_type="Metric")

    @pytest.mark.asyncio
    async def test_a_missing_roles_table_setting_refuses_metric_reads_too(self) -> None:
        """Without a roles table Cedar can't run, so a metric read fails closed, as every gated tool does."""
        with (
            patch.object(grant_resolver, "_ROLES_TABLE", ""),
            patch("coa_serve.role_resolver.resolve_profile", return_value=_profile("data-analyst")),
            pytest.raises(GrantResolutionError, match="Authorization is temporarily unavailable"),
        ):
            await resolve_grant(_caller(), "sales", cedar_action="readMetric", cedar_resource_type="Metric")

    @pytest.mark.asyncio
    async def test_the_status_read_fails_fast(self) -> None:
        dynamodb = _dynamodb("ACTIVE")
        with (
            patch("boto3.client", return_value=dynamodb) as client,
            patch.object(grant_resolver, "_ROLES_TABLE", "roles"),
            patch.dict("os.environ", {"NAMESPACES_TABLE_NAME": "namespaces"}),
            patch("coa_serve.role_resolver.resolve_profile", return_value=_profile("data-steward")),
            patch("coa_authorization.policy_loader.load_policies_for_roles", _seed_policies),
        ):
            await resolve_grant(_caller(), "sales", cedar_action="manageMetric", cedar_resource_type="Metric")
        config = client.call_args.kwargs["config"]
        assert config.retries["max_attempts"] <= 2 and config.read_timeout <= 10

    @pytest.mark.asyncio
    async def test_a_missing_namespaces_table_setting_denies_the_mutation(self) -> None:
        with (
            patch.object(grant_resolver, "_ROLES_TABLE", "roles"),
            patch.dict("os.environ", {"NAMESPACES_TABLE_NAME": ""}),
            patch("coa_serve.role_resolver.resolve_profile", return_value=_profile("data-steward")),
            patch("coa_authorization.policy_loader.load_policies_for_roles", _seed_policies),
            pytest.raises(GrantResolutionError, match="Authorization is temporarily unavailable"),
        ):
            await resolve_grant(_caller(), "sales", cedar_action="manageMetric", cedar_resource_type="Metric")


# ── Server: tool wiring and error surface ────────────────────────────────


@pytest.fixture
def _local_dev(monkeypatch):
    monkeypatch.setattr(server.config, "auth_enabled", False)

    async def resolved(*args, **kwargs):
        return CallerIdentity("alice", None, ["sales"], ["viewer"], {}), {"namespace": "sales"}

    monkeypatch.setattr(server, "_resolve_caller_and_profile", resolved)
    monkeypatch.setattr(server, "_get_lambda_client", lambda: object())


@pytest.mark.unit
class TestMetricToolServer:
    @pytest.mark.asyncio
    async def test_create_metric_sends_the_definition_and_returns_the_answer(self, monkeypatch, _local_dev) -> None:
        captured: dict = {}

        async def fake(lc, ns, definition, token, **kwargs):
            captured.update(ns=ns, definition=definition, authz=kwargs["authorizer_context"])
            return {"metric": {"name": definition["name"]}, "warnings": []}

        monkeypatch.setattr(server.metric_tools, "create_metric", fake)
        out = (await server.create_metric(None, "sales", **DEFINITION, clientToken="t-1")).structuredContent["result"]
        assert out == {"metric": {"name": "revenue"}, "warnings": []}
        assert captured["ns"] == "sales" and captured["authz"]["userId"] == "alice"
        assert captured["definition"]["clientToken"] == "t-1" and captured["definition"]["fragment"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("view", [None, "models"])
    async def test_get_metric_passes_the_view_through(self, monkeypatch, _local_dev, view) -> None:
        captured: dict = {}

        async def fake(lc, ns, name, token, **kwargs):
            captured.update(name=name, view=kwargs.get("view"))
            return {"model": {"name": name, "kind": "fragment"}}

        monkeypatch.setattr(server.metric_tools, "get_metric", fake)
        out = (await server.get_metric(None, "sales", "paid_with", view=view)).structuredContent["result"]
        assert out == {"model": {"name": "paid_with", "kind": "fragment"}}
        assert captured == {"name": "paid_with", "view": view}

    @pytest.mark.asyncio
    async def test_update_metric_puts_the_name_in_the_path_not_the_body(self, monkeypatch, _local_dev) -> None:
        captured: dict = {}

        async def fake(lc, ns, name, body, token, **kwargs):
            captured.update(name=name, body=body)
            return {"metric": {"name": name}}

        monkeypatch.setattr(server.metric_tools, "update_metric", fake)
        await server.update_metric(None, "sales", **DEFINITION)
        assert captured["name"] == "revenue" and "name" not in captured["body"]

    @pytest.mark.asyncio
    async def test_compile_metrics_sends_the_smithy_call(self, monkeypatch, _local_dev) -> None:
        captured: dict = {}

        async def fake(lc, ns, call, token, **kwargs):
            captured.update(call)
            return {"status": "ok", "language": "SQL", "query": "SELECT 1"}

        monkeypatch.setattr(server.metric_tools, "compile_metrics", fake)
        out = (
            await server.compile_metrics(None, "sales", "customer", metrics=["revenue"], segmentLogic="OR")
        ).structuredContent["result"]
        assert out["language"] == "SQL"
        assert (captured["entity"], captured["metrics"], captured["segmentLogic"]) == ("customer", ["revenue"], "OR")
        assert captured["orderBy"] is None and captured["limit"] is None  # reserved Smithy members, sent when set

    @pytest.mark.asyncio
    async def test_a_metric_service_error_carries_its_status_and_body(self, monkeypatch, _local_dev) -> None:
        body = json.dumps({"message": "Invalid request", "field": "metric.body-shape"})

        async def refused(*args, **kwargs):
            raise LambdaApiError(400, body)

        monkeypatch.setattr(server.metric_tools, "validate_metric", refused)
        with pytest.raises(ValueError, match="metric-service 400") as raised:
            await server.validate_metric(None, "sales", **DEFINITION)
        assert "metric.body-shape" in str(raised.value)

    @pytest.mark.asyncio
    async def test_a_metric_service_5xx_is_logged_and_not_handed_to_the_agent(self, monkeypatch, _local_dev) -> None:
        body = json.dumps({"message": "Traceback: KeyError 'internal_table_name'"})

        async def failed(*args, **kwargs):
            raise LambdaApiError(502, body)

        monkeypatch.setattr(server.metric_tools, "validate_metric", failed)
        with patch.object(server.logger, "error") as log, pytest.raises(ValueError) as raised:
            await server.validate_metric(None, "sales", **DEFINITION)
        assert str(raised.value) == "metric-service 502: internal error"
        assert log.call_args.kwargs["body"] == body and log.call_args.kwargs["status"] == 502

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("asked", "converts"), [({}, False), ({"convertToRawSql": True}, True)])
    async def test_update_metric_converts_to_raw_sql_only_when_the_agent_asks(
        self, monkeypatch, _local_dev, asked, converts
    ) -> None:
        captured: dict = {}

        async def fake(lc, namespace_id, name, body, token, **kwargs):
            captured.update(kwargs)
            return {"metric": {}}

        monkeypatch.setattr(server.metric_tools, "update_metric", fake)
        await server.update_metric(None, "sales", **DEFINITION, **asked)
        assert captured["convert_to_raw_sql"] is converts

    @pytest.mark.asyncio
    async def test_update_metric_sends_the_definition_without_its_name(self, monkeypatch, _local_dev) -> None:
        captured: dict = {}

        async def fake(lc, namespace_id, name, body, token, **kwargs):
            captured.update(name=name, body=body)
            return {"metric": {}}

        monkeypatch.setattr(server.metric_tools, "update_metric", fake)
        await server.update_metric(None, "sales", **DEFINITION)
        assert captured["name"] == DEFINITION["name"] and "name" not in captured["body"]
        assert captured["body"]["description"] == DEFINITION["description"]

    @pytest.mark.asyncio
    async def test_an_authorization_failure_is_a_tool_error(self, monkeypatch) -> None:
        monkeypatch.setattr(server.config, "auth_enabled", True)
        with pytest.raises(ValueError, match="Missing Authorization header"):
            await server.get_metric(_NoHeaderCtx(), "sales", "revenue")

    def test_every_metric_tool_is_registered_with_the_write_opt_in(self) -> None:
        import asyncio

        from mcp.server.fastmcp import FastMCP

        app = FastMCP(name="metric-tools")
        server.register_metric_tools(app, writes=True)
        metric = {tool.name for tool in asyncio.run(app.list_tools())}
        names = metric | {tool.name for tool in asyncio.run(server.mcp.list_tools())}
        assert set(ALL_METRIC_TOOLS) == metric
        assert set(TOOL_CEDAR_ACTION) == names - {"list_namespaces"}


class _NoHeaderCtx:
    class _Request:
        headers: dict = {}

    class _RequestContext:
        request = None

    def __init__(self) -> None:
        self.request_context = self._RequestContext()
        self.request_context.request = self._Request()


@pytest.mark.unit
class TestMetricToolErrors:
    @pytest.mark.asyncio
    async def test_an_unset_metric_service_lambda_is_a_clear_configuration_error(self) -> None:
        with (
            patch.object(metric_tools, "METRIC_SERVICE_LAMBDA", ""),
            pytest.raises(metric_tools.MetricServiceNotConfiguredError, match="METRIC_SERVICE_LAMBDA_ARN"),
        ):
            await metric_tools.get_metric(MagicMock(), "sales", "revenue", "Bearer t")
