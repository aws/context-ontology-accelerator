# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the MCP server tool handlers and auth/profile helpers.

Backend clients and delegates are mocked, so no network calls are made.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import jwt
import pytest
from coa_mcp import server
from coa_mcp.auth.grant_resolver import GrantResolutionError
from coa_mcp.tools.execution import ContextManagerError
from mcp.server.fastmcp.exceptions import ToolError

from .conftest import _TEST_AUDIENCE, _TEST_ISSUER, _TEST_KID, _private_key, create_test_token

# Stands in for the policy text ``_evaluate_cedar`` returns on allow. It is not
# valid Cedar, so every follow-up schema-view evaluation denies (fail closed).
_NO_POLICY_TEXT = "// stub policy text"


def _payload(result: Any) -> dict[str, Any]:
    """Return the caller-visible payload from a tool result."""
    return json.loads(result.content[0].text)


class _FakeRequest:
    """Minimal stand-in for a Starlette request with a headers mapping."""

    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


class _FakeRequestContext:
    def __init__(self, request: _FakeRequest | None) -> None:
        self.request = request


class _FakeCtx:
    """Fake FastMCP Context exposing request_context.request.headers."""

    def __init__(self, auth_header: str | None) -> None:
        headers = {"authorization": auth_header} if auth_header is not None else {}
        self.request_context = _FakeRequestContext(_FakeRequest(headers))


class _BadCtx:
    """Context whose request_context access raises — exercises the swallow branch."""

    @property
    def request_context(self):  # noqa: ANN201 - deliberate raise for test
        raise AttributeError("no request context")


class _NotificationCtx:
    """Fake FastMCP context that records lifecycle notifications."""

    def __init__(self, *, fail_progress: bool = False, fail_log: bool = False) -> None:
        self.events: list[tuple] = []
        self.fail_progress = fail_progress
        self.fail_log = fail_log

    async def report_progress(self, progress: float, total: float | None = None, message: str | None = None) -> None:
        self.events.append(("progress", progress, total, message))
        if self.fail_progress:
            raise RuntimeError("sensitive progress failure")

    async def info(self, message: str, **extra: Any) -> None:
        self.events.append(("info", message, extra))
        if self.fail_log:
            raise RuntimeError("sensitive log failure")

    async def debug(self, message: str, **extra: Any) -> None:
        self.events.append(("debug", message, extra))
        if self.fail_log:
            raise RuntimeError("sensitive log failure")


@pytest.fixture(autouse=True)
def _reset_singletons():
    """Reset lazy client singletons so each test starts clean."""
    server._lambda_client = None
    server._cm_client = None
    yield
    server._lambda_client = None
    server._cm_client = None


@pytest.mark.unit
class TestExecutionLifecycle:
    @pytest.mark.asyncio
    async def test_wrapper_emits_neutral_start_and_finish_around_operation(self):
        ctx = _NotificationCtx()

        async def operation():
            ctx.events.append(("operation",))
            return {"ok": True}

        result = await server._await_context_manager(ctx, "query", "corr-1", operation)

        assert result == {"ok": True}
        assert ctx.events == [
            ("progress", 0.0, None, "query started (request corr-1)"),
            ("info", "query started (request corr-1)", {}),
            ("operation",),
            ("progress", 1.0, None, "query finished (request corr-1)"),
            ("debug", "query finished (request corr-1)", {}),
        ]

    @pytest.mark.asyncio
    async def test_notification_failures_are_independent_and_do_not_change_result(self, monkeypatch):
        ctx = _NotificationCtx(fail_progress=True, fail_log=True)
        warnings = []
        monkeypatch.setattr(server.logger, "warning", lambda event, **fields: warnings.append((event, fields)))

        async def operation():
            return "semantic-result"

        assert await server._await_context_manager(ctx, "rag_retrieval", "corr-2", operation) == "semantic-result"
        assert [fields["notification"] for _, fields in warnings] == [
            "progress",
            "client_log",
            "progress",
            "client_log",
        ]
        assert all("sensitive" not in str(fields) for _, fields in warnings)

    @pytest.mark.asyncio
    async def test_ordinary_operation_error_gets_finish_then_same_exception(self):
        ctx = _NotificationCtx()
        expected = RuntimeError("backend")

        async def operation():
            raise expected

        with pytest.raises(RuntimeError) as caught:
            await server._await_context_manager(ctx, "translate_sparql", "corr-3", operation)

        assert caught.value is expected
        assert [event[0] for event in ctx.events] == ["progress", "info", "progress", "debug"]

    @pytest.mark.asyncio
    async def test_cancellation_propagates_without_finish(self):
        ctx = _NotificationCtx()

        async def operation():
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await server._await_context_manager(ctx, "graph_traversal", "corr-4", operation)

        assert [event[0] for event in ctx.events] == ["progress", "info"]

    @pytest.mark.asyncio
    async def test_cancellation_during_start_notification_does_not_create_operation(self):
        operation_created = False

        class CancellingCtx(_NotificationCtx):
            async def report_progress(
                self, progress: float, total: float | None = None, message: str | None = None
            ) -> None:
                raise asyncio.CancelledError

        async def operation():
            nonlocal operation_created
            operation_created = True

        with pytest.raises(asyncio.CancelledError):
            await server._await_context_manager(CancellingCtx(), "query", "corr-5", operation)

        assert operation_created is False

    @pytest.mark.parametrize(
        ("tool_name", "delegate_name", "arguments", "delegate_result"),
        [
            ("query", "execute_query", ("question", "sales"), {"result": {}}),
            (
                "translate_sparql",
                "execute_translate_sparql",
                ("question", "sales"),
                {"sparqlQuery": "SELECT ?s WHERE {}", "confidence": {"score": 1.0}},
            ),
            ("rag_retrieval", "execute_rag_retrieval", ("question", "sales"), {"chunks": []}),
            (
                "graph_traversal",
                "execute_graph_traversal",
                ("urn:c:1", "sales"),
                {"entities": [], "relationships": []},
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_handler_uses_one_correlation_id_for_delegate_notifications_and_audit(
        self, monkeypatch, _local_dev, tool_name, delegate_name, arguments, delegate_result
    ):
        ctx = _NotificationCtx()
        captured: dict[str, Any] = {}
        audits: list[dict[str, Any]] = []

        async def delegate(*args, **kwargs):
            captured["request_id"] = kwargs["request_id"]
            ctx.events.append(("delegate",))
            return delegate_result

        monkeypatch.setattr(server, "uuid4", lambda: "corr-handler")
        monkeypatch.setattr(server.execution, delegate_name, delegate)
        monkeypatch.setattr(server, "log_tool_invocation", lambda *args, **kwargs: audits.append(kwargs))

        await getattr(server, tool_name)(ctx, *arguments)

        assert captured["request_id"] == "corr-handler"
        assert ctx.events == [
            ("progress", 0.0, None, f"{tool_name} started (request corr-handler)"),
            ("info", f"{tool_name} started (request corr-handler)", {}),
            ("delegate",),
            ("progress", 1.0, None, f"{tool_name} finished (request corr-handler)"),
            ("debug", f"{tool_name} finished (request corr-handler)", {}),
        ]
        assert audits[-1]["correlation_id"] == "corr-handler"


def _serve_profile(namespace: str = "sales", allowed_metrics: list[str] | None = None):
    from coa_serve.role_resolver import ResolvedProfile as ServeProfile

    return ServeProfile(
        user_id="alice",
        groups=["viewer"],
        global_roles=["data-viewer"],
        resource_roles=[{"role": "namespace-reader", "resourceUID": namespace}],
        table_allowlist=["orders"],
        column_denylist={},
        allowed_metrics=allowed_metrics,
    )


def _namespace_caller(**claim_overrides):
    claims = {"email": "alice@example.com", **claim_overrides}
    return server.CallerIdentity(
        user_id="subject-1",
        agent_id=claims.get("agent_id") or claims.get("client_id"),
        namespaces=[],
        roles=["analysts"],
        raw_claims=claims,
        email="alice@example.com",
    )


@pytest.mark.unit
class TestListNamespacesTool:
    def test_context_uses_email_and_persisted_roles_only(self, monkeypatch):
        captured = {}

        def resolve_profile(**kwargs):
            captured.update(kwargs)
            return _serve_profile()

        monkeypatch.setattr("coa_serve.role_resolver.resolve_profile", resolve_profile)
        context = server._direct_user_namespace_context(_namespace_caller())
        assert captured == {
            "user_id": "alice@example.com",
            "email": "",
            "groups": ["analysts"],
            "namespace": "",
        }
        assert context["userId"] == "alice@example.com"
        assert context["sub"] == "subject-1"
        assert context["globalRoles"] == "data-viewer"

    @pytest.mark.parametrize("claim", ["agent_id", "agentIdentity"])
    def test_explicit_agent_assertion_fails_closed(self, monkeypatch, claim):
        monkeypatch.setattr(
            "coa_serve.role_resolver.resolve_profile",
            lambda **kwargs: pytest.fail("role lookup must not run"),
        )
        with pytest.raises(server.ClaimsExtractionError):
            server._direct_user_namespace_context(_namespace_caller(**{claim: "agent-1"}))

    def test_oauth_client_identity_remains_direct_user(self, monkeypatch):
        monkeypatch.setattr("coa_serve.role_resolver.resolve_profile", lambda **kwargs: _serve_profile())
        context = server._direct_user_namespace_context(_namespace_caller(client_id="mcp-client"))
        assert context["userId"] == "alice@example.com"

    def test_missing_email_fails_closed(self, monkeypatch):
        caller = _namespace_caller()
        caller = server.CallerIdentity(
            caller.user_id,
            caller.agent_id,
            caller.namespaces,
            caller.roles,
            {},
            "",
        )
        monkeypatch.setattr(
            "coa_serve.role_resolver.resolve_profile",
            lambda **kwargs: pytest.fail("role lookup must not run"),
        )
        with pytest.raises(server.ClaimsExtractionError):
            server._direct_user_namespace_context(caller)

    @pytest.mark.asyncio
    async def test_returns_selection_neutral_authorized_page(self, monkeypatch):
        caller = _namespace_caller()
        captured = {}
        monkeypatch.setattr(server, "_extract_bearer_token", lambda ctx: "token")
        monkeypatch.setattr(server, "extract_caller_identity", lambda header: caller)
        monkeypatch.setattr(
            server,
            "_direct_user_namespace_context",
            lambda identity: {"userId": "alice@example.com"},
        )
        monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
        monkeypatch.setattr(server, "log_tool_invocation", lambda *args, **kwargs: None)

        async def delegate(*args, **kwargs):
            captured.update(kwargs)
            return {"namespaces": [{"namespaceId": "ns-1", "name": "sales"}], "nextToken": "cursor"}

        monkeypatch.setattr(server.discovery, "list_namespaces", delegate)
        result = await server.list_namespaces(_FakeCtx("Bearer token"), maxResults=10)
        payload = _payload(result)
        assert result.isError is False
        assert payload["state"] == "OK"
        assert payload["namespaces"][0]["namespaceId"] == "ns-1"
        assert "selected" not in payload
        assert "default" not in payload
        assert captured["max_results"] == 10
        assert captured["authorizer_context"] == {"userId": "alice@example.com"}

    @pytest.mark.asyncio
    async def test_registered_with_read_only_open_world_annotations(self):
        tool = next(tool for tool in await server.mcp.list_tools() if tool.name == "list_namespaces")
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.openWorldHint is True

    @pytest.mark.asyncio
    async def test_role_read_failure_is_sanitized_service_failure(self, monkeypatch):
        caller = _namespace_caller()
        diagnostics = {}
        monkeypatch.setattr(server, "_extract_bearer_token", lambda ctx: "token")
        monkeypatch.setattr(server, "extract_caller_identity", lambda header: caller)
        monkeypatch.setattr(
            server,
            "_direct_user_namespace_context",
            lambda identity: (_ for _ in ()).throw(server.NamespaceRoleResolutionError("sensitive role failure")),
        )
        monkeypatch.setattr(server, "log_tool_invocation", lambda *args, **kwargs: None)
        monkeypatch.setattr(server.logger, "warning", lambda event, **kwargs: diagnostics.update(event=event, **kwargs))

        result = await server.list_namespaces(_FakeCtx("Bearer token"))

        assert result.structuredContent["result"]["code"] == "SERVICE_UNAVAILABLE"
        assert "sensitive role failure" not in result.content[0].text
        assert diagnostics["boundary"] == "role_resolution"
        assert diagnostics["correlation_id"] == result.structuredContent["result"]["correlationId"]

    @pytest.mark.asyncio
    async def test_backend_failure_retains_safe_diagnostics(self, monkeypatch):
        caller = _namespace_caller()
        diagnostics = {}
        monkeypatch.setattr(server, "_extract_bearer_token", lambda ctx: "token")
        monkeypatch.setattr(server, "extract_caller_identity", lambda header: caller)
        monkeypatch.setattr(server, "_direct_user_namespace_context", lambda identity: {"userId": caller.email})
        monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
        monkeypatch.setattr(server, "log_tool_invocation", lambda *args, **kwargs: None)
        monkeypatch.setattr(server.logger, "warning", lambda event, **kwargs: diagnostics.update(event=event, **kwargs))

        async def unavailable(*args, **kwargs):
            raise server.LambdaApiError(503, "sensitive backend body")

        monkeypatch.setattr(server.discovery, "list_namespaces", unavailable)
        result = await server.list_namespaces(_FakeCtx("Bearer token"))

        assert result.structuredContent["result"]["code"] == "SERVICE_UNAVAILABLE"
        assert "sensitive backend body" not in result.content[0].text
        assert diagnostics["boundary"] == "lambda_api"
        assert diagnostics["status"] == 503
        assert diagnostics["correlation_id"] == result.structuredContent["result"]["correlationId"]


@pytest.mark.unit
class TestExtractBearerToken:
    def test_auth_disabled_returns_empty_string(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", False)
        assert server._extract_bearer_token(_FakeCtx("Bearer abc")) == ""

    def test_none_context_when_auth_enabled_raises(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)
        with pytest.raises(ValueError, match="request context is None"):
            server._extract_bearer_token(None)

    def test_strips_bearer_prefix(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)
        assert server._extract_bearer_token(_FakeCtx("Bearer my-jwt")) == "my-jwt"

    def test_returns_raw_header_without_bearer_prefix(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)
        assert server._extract_bearer_token(_FakeCtx("raw-token-value")) == "raw-token-value"

    def test_missing_header_raises(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)
        with pytest.raises(ValueError, match="no Authorization header"):
            server._extract_bearer_token(_FakeCtx(None))

    def test_context_access_error_raises(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)
        with pytest.raises(ValueError, match="no Authorization header"):
            server._extract_bearer_token(_BadCtx())


@pytest.mark.unit
class TestBuildAuthorizerContext:
    def test_builds_context_from_caller_and_profile(self):
        caller = server.CallerIdentity(
            user_id="alice",
            agent_id="agent-1",
            namespaces=["sales"],
            roles=["viewer", "editor"],
            raw_claims={"email": "alice@example.com"},
        )
        ctx = server._build_authorizer_context(caller, {"globalRoles": ["data-viewer"]})
        assert ctx["principalId"] == "alice"
        assert ctx["userId"] == "alice"
        assert ctx["email"] == "alice@example.com"
        assert ctx["groups"] == "viewer,editor"
        assert ctx["groupsJson"] == '["viewer","editor"]'
        assert ctx["globalRoles"] == "data-viewer"

    def test_email_falls_back_to_user_id(self):
        caller = server.CallerIdentity(
            user_id="bob",
            agent_id=None,
            namespaces=[],
            roles=[],
            raw_claims={},
        )
        ctx = server._build_authorizer_context(caller, {})
        assert ctx["email"] == "bob"
        assert ctx["groups"] == ""


@pytest.mark.unit
class TestResolveCallerAndProfile:
    @pytest.mark.asyncio
    async def test_auth_disabled_returns_local_dev(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", False)
        caller, profile = await server._resolve_caller_and_profile("ns1", None)
        assert caller.user_id == "local-dev"
        assert profile == {"namespace": "ns1"}

    @pytest.mark.asyncio
    async def test_auth_disabled_swallows_context_error(self, monkeypatch):
        """A context that raises during header access must not break local-dev mode."""
        monkeypatch.setattr(server.config, "auth_enabled", False)
        caller, _ = await server._resolve_caller_and_profile("ns1", _BadCtx())
        assert caller.user_id == "local-dev"

    @pytest.mark.asyncio
    async def test_auth_enabled_resolves_profile(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)
        # A realistic auth-enabled deployment has a roles table; the Cedar gate
        # then runs and must allow before the profile resolves.
        monkeypatch.setattr("coa_mcp.auth.grant_resolver._ROLES_TABLE", "test-roles-table")
        monkeypatch.setattr("coa_mcp.auth.grant_resolver._evaluate_cedar", lambda *a, **k: _NO_POLICY_TEXT)
        monkeypatch.setattr(
            "coa_serve.role_resolver.resolve_profile",
            lambda **kwargs: _serve_profile(),
        )
        token = create_test_token(user_id="alice", namespaces=["sales"], roles=["viewer"])
        caller, profile = await server._resolve_caller_and_profile(
            "sales", _FakeCtx(f"Bearer {token}"), cedar_action="viewNamespace"
        )
        assert caller.user_id == "alice"
        assert profile["namespace"] == "sales"
        assert profile["idpGroups"] == ["viewer"]

    @pytest.mark.asyncio
    async def test_email_claim_overrides_user_id(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)
        monkeypatch.setattr(
            "coa_serve.role_resolver.resolve_profile",
            lambda **kwargs: _serve_profile(),
        )
        payload = {
            "sub": "alice",
            "email": "alice@example.com",
            "namespaces": ["sales"],
            "cognito:groups": ["viewer"],
            "iss": _TEST_ISSUER,
            "aud": _TEST_AUDIENCE,
            "exp": int(time.time()) + 3600,
        }
        token = jwt.encode(payload, _private_key, algorithm="RS256", headers={"kid": _TEST_KID})
        _, profile = await server._resolve_caller_and_profile("sales", _FakeCtx(f"Bearer {token}"))
        assert profile["userId"] == "alice@example.com"


@pytest.mark.unit
class TestClientSingletons:
    def test_lambda_client_is_cached(self, monkeypatch):
        created: list[str] = []

        def fake_ctor(region):
            created.append(region)
            return object()

        monkeypatch.setattr(server, "LambdaClient", fake_ctor)
        first = server._get_lambda_client()
        second = server._get_lambda_client()
        assert first is second
        assert created == [server.config.aws_region]

    def test_cm_client_missing_arn_raises(self, monkeypatch):
        monkeypatch.delenv("CM_RUNTIME_ARN", raising=False)
        with pytest.raises(RuntimeError, match="CM_RUNTIME_ARN"):
            server._get_cm_client()

    def test_cm_client_is_cached(self, monkeypatch):
        monkeypatch.setenv("CM_RUNTIME_ARN", "arn:aws:bedrock-agentcore:us-east-1:1:runtime/cm")
        created: list[dict] = []

        def fake_ctor(runtime_arn, region):
            created.append({"arn": runtime_arn, "region": region})
            return object()

        monkeypatch.setattr(server, "ContextManagerClient", fake_ctor)
        first = server._get_cm_client()
        second = server._get_cm_client()
        assert first is second
        assert len(created) == 1


@pytest.fixture
def _local_dev(monkeypatch, request):
    """Run tools in local-dev (auth-disabled) mode with a mocked Lambda client."""
    monkeypatch.setattr(server.config, "auth_enabled", False)
    monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
    monkeypatch.setattr(server, "_get_cm_client", lambda: object())
    if request.cls and request.cls.__name__ in {"TestListMetricsTool", "TestDescribeSchemaTool"}:
        # Adapter tests use a trusted identity; no-identity refusal is tested separately against the real helper.
        async def resolved(*args, **kwargs):
            return server.CallerIdentity("alice", None, ["sales"], ["viewer"], {}), {"namespace": "sales"}

        monkeypatch.setattr(server, "_resolve_caller_and_profile", resolved)


@pytest.mark.unit
class TestListMetricsTool:
    @pytest.mark.asyncio
    async def test_returns_serialized_metrics(self, monkeypatch, _local_dev):
        async def fake_delegate(lc, ns, token, **kwargs):
            return {"metrics": [{"name": "Revenue"}], "namespace": ns}

        monkeypatch.setattr(server.discovery, "list_metrics", fake_delegate)
        out = await server.list_metrics(None, "sales")
        parsed = json.loads(out.content[0].text)
        assert out.structuredContent == {"result": parsed}
        assert out.isError is False
        assert parsed["state"] == "OK"
        assert parsed["metrics"][0]["name"] == "Revenue"
        assert parsed["namespace"] == "sales"

    @pytest.mark.asyncio
    async def test_authenticated_caller_passes_authorizer_context(self, monkeypatch, _local_dev):
        captured: dict = {}

        async def fake_delegate(lc, ns, token, **kwargs):
            captured["authorizer_context"] = kwargs.get("authorizer_context")
            return {"metrics": []}

        monkeypatch.setattr(server.discovery, "list_metrics", fake_delegate)
        await server.list_metrics(None, "sales")
        assert captured["authorizer_context"]["userId"] == "alice"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("visibility", "expected"),
        [
            ({}, ("false", "false")),
            ({"viewSource": True, "viewOntology": True}, ("true", "true")),
            ({"viewSource": True, "viewOntology": False}, ("true", "false")),
        ],
    )
    async def test_authenticated_call_forwards_schema_flags(self, monkeypatch, visibility, expected):
        """The metric service withholds SQL/tables/concepts unless these flags are "true";
        they come from the decisions resolve_grant cached on the profile (no reload)."""
        monkeypatch.setattr(server.config, "auth_enabled", True)
        monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
        monkeypatch.setattr(server, "_extract_bearer_token", lambda ctx: "tok")

        async def fake_resolve(
            namespace_id, ctx, cedar_action=None, cedar_resource_type=None, require_metric_identity=False
        ):
            caller = server.CallerIdentity(
                user_id="u@example.com", agent_id=None, namespaces=[namespace_id], roles=[], raw_claims={}
            )
            return caller, {
                "userId": "u@example.com",
                "globalRoles": [],
                "resourceRoles": [],
                "schemaVisibility": visibility,
            }

        captured: dict = {}

        async def fake_delegate(lc, ns, token, **kwargs):
            captured["ctx"] = kwargs.get("authorizer_context")
            return {"metrics": []}

        monkeypatch.setattr(server, "_resolve_caller_and_profile", fake_resolve)
        monkeypatch.setattr(server.discovery, "list_metrics", fake_delegate)
        await server.list_metrics(None, "sales")
        assert (captured["ctx"]["canViewSource"], captured["ctx"]["canViewOntology"]) == expected

    @pytest.mark.asyncio
    async def test_auth_error_maps_to_value_error(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)
        result = await server.list_metrics(_FakeCtx(None), "sales")
        assert result.isError is True
        assert result.structuredContent == {
            "result": {
                "code": "AUTHENTICATION_REQUIRED",
                "message": "Authentication is required.",
            }
        }

    @pytest.mark.asyncio
    async def test_backend_error_reraised(self, monkeypatch, _local_dev):
        async def boom(lc, ns, token, **kwargs):
            raise RuntimeError("lambda exploded")

        monkeypatch.setattr(server.discovery, "list_metrics", boom)
        result = await server.list_metrics(None, "sales")
        assert result.isError is True
        assert result.structuredContent["result"]["code"] == "INTERNAL_ERROR"
        assert "lambda exploded" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_auth_enabled_builds_authorizer_context(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)
        monkeypatch.setattr("coa_mcp.auth.grant_resolver._ROLES_TABLE", "test-roles-table")
        monkeypatch.setattr("coa_mcp.auth.grant_resolver._evaluate_cedar", lambda *a, **k: _NO_POLICY_TEXT)
        monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
        monkeypatch.setattr(
            "coa_serve.role_resolver.resolve_profile",
            lambda **kwargs: _serve_profile(),
        )
        captured: dict = {}

        async def fake_delegate(lc, ns, token, **kwargs):
            captured["authorizer_context"] = kwargs.get("authorizer_context")
            captured["token"] = token
            return {"metrics": []}

        monkeypatch.setattr(server.discovery, "list_metrics", fake_delegate)
        token = create_test_token(user_id="alice", namespaces=["sales"], roles=["viewer"])
        await server.list_metrics(_FakeCtx(f"Bearer {token}"), "sales")
        assert captured["authorizer_context"] is not None
        assert captured["authorizer_context"]["principalId"] == "alice"
        assert captured["token"] == token

    @pytest.mark.asyncio
    async def test_forwards_next_token(self, monkeypatch, _local_dev):
        """``nextToken`` reaches the helper as ``next_token``; ``status`` is not exposed (backend ignores it)."""
        captured: dict = {}

        async def fake_delegate(lc, ns, token, **kwargs):
            captured.update(kwargs)
            return {"metrics": [], "nextToken": None}

        monkeypatch.setattr(server.discovery, "list_metrics", fake_delegate)
        await server.list_metrics(None, "sales", nextToken="cursor-abc")
        assert captured["next_token"] == "cursor-abc"
        assert "status" not in captured
        assert captured["view"] is None

    @pytest.mark.asyncio
    async def test_forwards_view(self, monkeypatch, _local_dev):
        captured: dict = {}

        async def fake_delegate(lc, ns, token, **kwargs):
            captured.update(kwargs)
            return {"models": []}

        monkeypatch.setattr(server.discovery, "list_metrics", fake_delegate)
        result = await server.list_metrics(None, "sales", view="models")
        assert captured["view"] == "models"
        assert result.structuredContent["result"] == {"models": [], "state": "EMPTY"}

    @pytest.mark.asyncio
    async def test_metric_label_reaches_the_tool_output(self, monkeypatch, _local_dev):
        """The display-only ``label`` stays in the output so an agent can show it."""

        async def fake_delegate(lc, ns, token, **kwargs):
            return {"metrics": [{"name": "revenue_total", "label": "売上合計"}, {"name": "order_count"}]}

        monkeypatch.setattr(server.discovery, "list_metrics", fake_delegate)
        result = await server.list_metrics(None, "sales")
        parsed = json.loads(result.content[0].text)
        assert parsed["metrics"][0]["label"] == "売上合計"
        assert "label" not in parsed["metrics"][1]

    @pytest.mark.asyncio
    async def test_description_says_label_is_display_only(self):
        """Without this an agent seeing ``label: 売上合計`` would put the label in its query."""
        tools = await server.mcp.list_tools()
        description = next(t for t in tools if t.name == "list_metrics").description or ""
        assert "``label`` is for display only" in description
        assert "``name`` or its synonyms" in description


@pytest.mark.unit
class TestDescribeSchemaTool:
    @pytest.mark.asyncio
    async def test_returns_serialized_classes(self, monkeypatch, _local_dev):
        async def fake_delegate(lc, ns, token, **kwargs):
            return {"classes": [{"label": "Order"}], "ontologyVersion": "v2"}

        monkeypatch.setattr(server.discovery, "describe_schema", fake_delegate)
        out = await server.describe_schema(None, "sales")
        parsed = json.loads(out.content[0].text)
        assert out.structuredContent == {"result": parsed}
        assert out.isError is False
        assert parsed["state"] == "OK"
        assert parsed["classes"][0]["label"] == "Order"

    @pytest.mark.asyncio
    async def test_forwards_class_filter(self, monkeypatch, _local_dev):
        """``classFilter`` reaches the discovery helper."""
        captured: dict = {}

        async def fake_delegate(lc, ns, token, **kwargs):
            captured.update(kwargs)
            return {"classes": []}

        monkeypatch.setattr(server.discovery, "describe_schema", fake_delegate)
        await server.describe_schema(None, "sales", classFilter="https://schema.org/Order")
        assert captured["class_filter"] == "https://schema.org/Order"

    @pytest.mark.asyncio
    async def test_grant_error_maps_to_value_error(self, monkeypatch):
        monkeypatch.setattr(server.config, "auth_enabled", True)

        async def deny(*args, **kwargs):
            raise GrantResolutionError("nope")

        monkeypatch.setattr(server, "resolve_grant", deny)
        token = create_test_token(user_id="alice", namespaces=["sales"])
        result = await server.describe_schema(_FakeCtx(f"Bearer {token}"), "sales")
        assert result.isError is True
        assert result.structuredContent == {
            "result": {
                "code": "NAMESPACE_UNAVAILABLE",
                "message": "The namespace is unavailable.",
            }
        }
        assert "nope" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_backend_error_reraised(self, monkeypatch, _local_dev):
        async def boom(*args, **kwargs):
            raise RuntimeError("ontology proxy down")

        monkeypatch.setattr(server.discovery, "describe_schema", boom)
        result = await server.describe_schema(None, "sales")
        assert result.isError is True
        assert result.structuredContent["result"]["code"] == "INTERNAL_ERROR"
        assert "ontology proxy down" not in result.content[0].text


@pytest.mark.unit
class TestQueryTool:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", [None, False, True])
    async def test_forwards_name_catalog_without_setting_an_implicit_default(self, monkeypatch, _local_dev, value):
        captured = {}

        async def fake_delegate(cm, query_text, ns, profile, token, **kwargs):
            captured.update(kwargs)
            return {"result": {}}

        monkeypatch.setattr(server.execution, "execute_query", fake_delegate)
        await server.query(None, "hi", "sales", nameCatalog=value)
        assert captured["name_catalog"] is value

    @pytest.mark.asyncio
    async def test_returns_serialized_result(self, monkeypatch, _local_dev):
        # Return the Smithy envelope shape so the tool can pass it through.
        async def fake_delegate(cm, query_text, ns, profile, token, **kwargs):
            return {
                "result": {"tier": 2, "confidence": {"score": 0.9}, "resultRows": [{"n": 1}]},
                "requestId": "req-1",
                "sessionId": "sess-1",
            }

        monkeypatch.setattr(server.execution, "execute_query", fake_delegate)
        out = await server.query(None, "revenue?", "sales")
        parsed = _payload(out)
        # Envelope surfaces top-level, matching data-layer's Query output.
        assert parsed["result"]["tier"] == 2
        assert parsed["result"]["resultRows"] == [{"n": 1}]
        assert parsed["requestId"] == "req-1"
        assert parsed["sessionId"] == "sess-1"

    @pytest.mark.asyncio
    async def test_forwards_tool_args(self, monkeypatch, _local_dev):
        """The tool accepts Smithy camelCase from callers (tierOverride,
        maxResults, includeSupporting) and hands the helper snake_case."""
        captured: dict = {}

        async def fake_delegate(cm, query_text, ns, profile, token, **kwargs):
            captured.update(kwargs)
            captured["query"] = query_text
            return {"result": {"tier": 1}}

        monkeypatch.setattr(server.execution, "execute_query", fake_delegate)
        await server.query(None, "hi", "sales", tierOverride=1, maxResults=5, includeSupporting=False)
        assert captured["query"] == "hi"
        assert captured["tier_override"] == 1
        assert captured["max_results"] == 5
        assert captured["include_supporting"] is False

    @pytest.mark.asyncio
    async def test_cm_error_preserves_status_code(self, monkeypatch, _local_dev):
        """When CM returns a >=400 the tool must surface the code, not
        collapse it into a generic Python exception.
        Same posture as data-layer's ``_error_response(status_code, message)``."""

        async def deny(cm, query_text, ns, profile, token, **kwargs):
            raise ContextManagerError(403, "Access denied on namespace 'sales'")

        monkeypatch.setattr(server.execution, "execute_query", deny)
        result = await server.query(None, "hi", "sales")
        assert result.structuredContent["result"]["code"] == "NAMESPACE_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_forwards_new_smithy_inputs(self, monkeypatch, _local_dev):
        """execute, dimensions and mode reach the helper; ``timeoutMs`` defaults to None."""
        captured: dict = {}

        async def fake_delegate(cm, query_text, ns, profile, token, **kwargs):
            captured.update(kwargs)
            return {"result": {}}

        monkeypatch.setattr(server.execution, "execute_query", fake_delegate)
        await server.query(
            None,
            "hi",
            "sales",
            execute=False,
            mode="deep-reasoning",
            dimensions=[{"name": "region", "value": "us-east"}],
        )
        assert captured["execute"] is False
        assert captured["mode"] == "deep-reasoning"
        assert captured["dimensions"] == [{"name": "region", "value": "us-east"}]
        # Not passed -> forwarded as None (helper then omits it from the payload).
        assert captured.get("timeout_ms") is None

    @pytest.mark.asyncio
    async def test_forwards_timeout_ms(self, monkeypatch, _local_dev):
        """camelCase ``timeoutMs`` reaches the helper as ``timeout_ms``."""
        captured: dict = {}

        async def fake_delegate(cm, query_text, ns, profile, token, **kwargs):
            captured.update(kwargs)
            return {"result": {}}

        monkeypatch.setattr(server.execution, "execute_query", fake_delegate)
        await server.query(None, "hi", "sales", timeoutMs=5000)
        assert captured["timeout_ms"] == 5000

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({}, True),
            ({"includeDebugInfo": None}, True),
            ({"includeDebugInfo": True}, True),
            ({"includeDebugInfo": False}, False),
        ],
    )
    @pytest.mark.asyncio
    async def test_forwards_include_debug_info(self, monkeypatch, _local_dev, kwargs, expected):
        """camelCase ``includeDebugInfo`` reaches the helper as ``include_debug_info``; ``null`` is the default."""
        captured: dict = {}

        async def fake_delegate(cm, query_text, ns, profile, token, **kw):
            captured.update(kw)
            return {"result": {}}

        monkeypatch.setattr(server.execution, "execute_query", fake_delegate)
        await server.query(None, "hi", "sales", **kwargs)
        assert captured["include_debug_info"] is expected

    @pytest.mark.asyncio
    async def test_forwards_clarification_options(self, monkeypatch, _local_dev):
        """The ``query`` tool hands ``allowClarification`` and ``answersClarification`` to the helper."""
        captured: dict = {}

        async def fake_delegate(cm, query_text, ns, profile, token, **kwargs):
            captured.update(kwargs)
            return {"result": {}}

        monkeypatch.setattr(server.execution, "execute_query", fake_delegate)
        await server.query(None, "hi", "sales")
        assert captured["allow_clarification"] is None and captured["answers_clarification"] is None
        reply = {"id": "clr_1", "text": "the net one"}
        await server.query(None, "hi", "sales", allowClarification=False, answersClarification=reply)
        assert captured["allow_clarification"] is False and captured["answers_clarification"] == reply

    @pytest.mark.asyncio
    async def test_forwards_session_id(self, monkeypatch, _local_dev):
        """The ``query`` tool hands ``sessionId`` to the helper as ``session_id``
        so an agent client can continue a conversation; absent, it forwards None
        and serve starts a fresh session."""
        captured: dict = {}

        async def fake_delegate(cm, query_text, ns, profile, token, **kwargs):
            captured.update(kwargs)
            return {"result": {}}

        monkeypatch.setattr(server.execution, "execute_query", fake_delegate)
        await server.query(None, "hi", "sales")
        assert captured["session_id"] is None
        await server.query(None, "what about Fresno County?", "bird", sessionId="01HQ8XK7S9ABCDEF0123456789")
        assert captured["session_id"] == "01HQ8XK7S9ABCDEF0123456789"

    @pytest.mark.asyncio
    async def test_backend_error_reraised(self, monkeypatch, _local_dev):
        async def boom(*args, **kwargs):
            raise RuntimeError("cm down")

        monkeypatch.setattr(server.execution, "execute_query", boom)
        result = await server.query(None, "hi", "sales")
        assert result.structuredContent["result"]["code"] == "INTERNAL_ERROR"


@pytest.mark.unit
class TestTranslateSparqlTool:
    @pytest.mark.asyncio
    async def test_returns_serialized_sparql(self, monkeypatch, _local_dev):
        async def fake_delegate(cm, text, ns, profile, token, **kwargs):
            return {"sparqlQuery": "SELECT ?x", "confidence": {"score": 0.9}}

        monkeypatch.setattr(server.execution, "execute_translate_sparql", fake_delegate)
        out = await server.translate_sparql(None, "revenue", "sales")
        parsed = _payload(out)
        assert parsed["sparqlQuery"] == "SELECT ?x"

    @pytest.mark.asyncio
    async def test_backend_error_reraised(self, monkeypatch, _local_dev):
        async def boom(*args, **kwargs):
            raise RuntimeError("translate failed")

        monkeypatch.setattr(server.execution, "execute_translate_sparql", boom)
        result = await server.translate_sparql(None, "revenue", "sales")
        assert result.structuredContent["result"]["code"] == "INTERNAL_ERROR"


@pytest.mark.unit
class TestRagRetrievalTool:
    @pytest.mark.asyncio
    async def test_returns_serialized_chunks(self, monkeypatch, _local_dev):
        captured: dict = {}

        async def fake_delegate(cm, query_text, ns, profile, token, **kwargs):
            captured.update(kwargs)
            return {"chunks": [{"text": "chunk"}]}

        monkeypatch.setattr(server.execution, "execute_rag_retrieval", fake_delegate)
        # Smithy camelCase at the tool boundary (topK, minScore).
        out = await server.rag_retrieval(None, "revenue", "sales", topK=3, minScore=0.5)
        parsed = _payload(out)
        assert parsed["chunks"][0]["text"] == "chunk"
        assert captured["top_k"] == 3
        assert captured["min_score"] == 0.5

    @pytest.mark.asyncio
    async def test_forwards_source_and_entity_filters(self, monkeypatch, _local_dev):
        """``sourceFilter`` and ``entityFilter`` reach the helper."""
        captured: dict = {}

        async def fake_delegate(cm, query_text, ns, profile, token, **kwargs):
            captured.update(kwargs)
            return {"chunks": []}

        monkeypatch.setattr(server.execution, "execute_rag_retrieval", fake_delegate)
        await server.rag_retrieval(
            None,
            "revenue",
            "sales",
            sourceFilter=["doc-1", "doc-2"],
            entityFilter=["urn:e:1"],
        )
        assert captured["source_filter"] == ["doc-1", "doc-2"]
        assert captured["entity_filter"] == ["urn:e:1"]

    @pytest.mark.asyncio
    async def test_backend_error_reraised(self, monkeypatch, _local_dev):
        async def boom(*args, **kwargs):
            raise RuntimeError("kb search failed")

        monkeypatch.setattr(server.execution, "execute_rag_retrieval", boom)
        result = await server.rag_retrieval(None, "revenue", "sales")
        assert result.structuredContent["result"]["code"] == "INTERNAL_ERROR"


@pytest.mark.unit
class TestGraphTraversalTool:
    @pytest.mark.asyncio
    async def test_returns_serialized_graph(self, monkeypatch, _local_dev):
        async def fake_delegate(cm, start_uri, ns, profile, token, **kwargs):
            return {"entities": [{"uri": start_uri}], "relationships": []}

        monkeypatch.setattr(server.execution, "execute_graph_traversal", fake_delegate)
        out = await server.graph_traversal(None, "urn:c:1", "sales")
        parsed = _payload(out)
        assert parsed["entities"][0]["uri"] == "urn:c:1"

    @pytest.mark.asyncio
    async def test_invalid_direction_returns_invalid_request(self, monkeypatch, _local_dev):
        async def bad_direction(*args, **kwargs):
            raise server.execution.RequestValidationError("Invalid direction 'x'")

        monkeypatch.setattr(server.execution, "execute_graph_traversal", bad_direction)
        result = await server.graph_traversal(None, "urn:c:1", "sales", direction="x")
        assert result.structuredContent["result"]["code"] == "INVALID_REQUEST"

    @pytest.mark.asyncio
    async def test_unexpected_value_error_returns_internal_error(self, monkeypatch, _local_dev):
        async def internal_bug(*args, **kwargs):
            raise ValueError("unexpected decoder state")

        monkeypatch.setattr(server.execution, "execute_graph_traversal", internal_bug)
        result = await server.graph_traversal(None, "urn:c:1", "sales")
        assert result.structuredContent["result"]["code"] == "INTERNAL_ERROR"
        assert "unexpected decoder state" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_forwards_relationship_filter(self, monkeypatch, _local_dev):
        """``relationshipFilter`` reaches the helper."""
        captured: dict = {}

        async def fake_delegate(cm, start_uri, ns, profile, token, **kwargs):
            captured.update(kwargs)
            return {"entities": [], "relationships": []}

        monkeypatch.setattr(server.execution, "execute_graph_traversal", fake_delegate)
        await server.graph_traversal(
            None,
            "urn:c:1",
            "sales",
            relationshipFilter=["skos:related"],
        )
        assert captured["relationship_filter"] == ["skos:related"]


@pytest.mark.unit
class TestExecutionToolErrorMapping:
    @pytest.mark.parametrize(
        ("tool_name", "delegate_name", "arguments"),
        [
            ("query", "execute_query", (None, "question", "sales")),
            ("translate_sparql", "execute_translate_sparql", (None, "question", "sales")),
            ("rag_retrieval", "execute_rag_retrieval", (None, "question", "sales")),
            ("graph_traversal", "execute_graph_traversal", (None, "urn:c:1", "sales")),
        ],
    )
    @pytest.mark.parametrize(
        ("status_code", "expected_code"),
        [
            (400, "INVALID_REQUEST"),
            (401, "AUTHENTICATION_REQUIRED"),
            (403, "NAMESPACE_UNAVAILABLE"),
            (404, "NAMESPACE_UNAVAILABLE"),
            (500, "SERVICE_UNAVAILABLE"),
        ],
    )
    @pytest.mark.asyncio
    async def test_context_manager_status_maps_for_every_execution_tool(
        self,
        monkeypatch,
        _local_dev,
        tool_name,
        delegate_name,
        arguments,
        status_code,
        expected_code,
    ):
        async def fail(*args, **kwargs):
            raise ContextManagerError(status_code, "backend detail")

        monkeypatch.setattr(server.execution, delegate_name, fail)
        monkeypatch.setattr(server, "uuid4", lambda: "corr-error")
        result = await getattr(server, tool_name)(*arguments)
        assert result.structuredContent["result"]["code"] == expected_code
        assert result.structuredContent["result"]["correlationId"] == "corr-error"
        assert "backend detail" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_query_whose_pinned_tier_finds_nothing_is_empty_not_namespace_unavailable(
        self, monkeypatch, _local_dev
    ):
        async def no_result(*args, **kwargs):
            raise ContextManagerError(404, "No result for the requested tier", error_type="NoResultError")

        monkeypatch.setattr(server.execution, "execute_query", no_result)
        result = await server.query(None, "question", "sales", tierOverride=2)
        assert result.isError is False
        assert result.structuredContent["result"]["state"] == "EMPTY"
        assert result.structuredContent["result"]["result"] == {"resultRows": []}


# What bedrock-agentcore 1.18.1 sends when an exception escapes serve's entrypoint: no statusCode,
# and the exception's own text in "error".
_SDK_STREAM_ERROR = {
    "error": "An error occurred (AccessDeniedException) when calling the ListEvents operation: "
    "arn:aws:bedrock-agentcore:us-east-1:111122223333:memory/m-x",
    "error_type": "ClientError",
    "message": "An error occurred during streaming",
}


@pytest.mark.unit
class TestQueryToolSdkStreamError:
    """A successful answer has no statusCode either, so the SDK event's shape tells the two apart."""

    @staticmethod
    def _serve_answers(monkeypatch, answer: dict) -> list[dict]:
        async def resolved(*args, **kwargs):
            return server.CallerIdentity("alice", None, ["sales"], ["viewer"], {}), {"namespace": "sales"}

        class FakeCm:
            async def invoke(self, payload, bearer_token, *, runtime_session_id=None):
                return dict(answer)

        audits: list[dict] = []
        monkeypatch.setattr(server, "_resolve_caller_and_profile", resolved)
        monkeypatch.setattr(server, "_get_cm_client", FakeCm)
        monkeypatch.setattr(server, "log_tool_invocation", lambda *args, **kwargs: audits.append(kwargs))
        return audits

    @pytest.mark.asyncio
    async def test_the_sdk_error_event_is_a_failure_without_its_text(self, monkeypatch, _local_dev):
        audits = self._serve_answers(monkeypatch, _SDK_STREAM_ERROR)
        result = await server.query(None, "question", "sales", sessionId="s1")
        assert result.isError is True
        assert result.structuredContent["result"]["code"] == "SERVICE_UNAVAILABLE"
        assert [entry.get("success") for entry in audits] == [False]
        shown = json.dumps(result.structuredContent) + result.content[0].text + json.dumps(audits)
        assert "memory/m-x" not in shown and "AccessDenied" not in shown

    @pytest.mark.asyncio
    async def test_a_success_without_a_status_code_stays_ok(self, monkeypatch, _local_dev):
        answer = {"result": {"resultRows": [{"n": 1}]}, "requestId": "r1", "sessionId": "s1"}
        audits = self._serve_answers(monkeypatch, answer)
        result = await server.query(None, "question", "sales", sessionId="s1")
        assert result.isError is False
        assert result.structuredContent["result"]["state"] == "OK"
        assert [entry.get("success", True) for entry in audits] == [True]


@pytest.mark.unit
class TestQueryToolClarificationReply:
    @pytest.mark.asyncio
    async def test_a_malformed_reply_reaches_serve_and_its_400_is_invalid_request(self, monkeypatch, _local_dev):
        """The MCP server forwards a malformed ``answersClarification`` and maps serve's 400.

        The integration test sees only ``INVALID_REQUEST``, which local validation could also
        return; this pins that the reply reaches the context manager unchanged and that the
        code comes from serve's 400, with no backend detail in the result.
        """
        reply = {"id": "c", "extra": 1}
        forwarded: dict = {}

        async def serve_refuses(*args, **kwargs):
            forwarded.update(kwargs)
            raise ContextManagerError(400, "answers_clarification has unknown field 'extra'")

        monkeypatch.setattr(server.execution, "execute_query", serve_refuses)
        result = await server.query(None, "What tables are available?", "sales", answersClarification=reply)

        assert forwarded["answers_clarification"] == reply
        assert result.isError
        assert result.structuredContent["result"]["code"] == "INVALID_REQUEST"
        assert result.structuredContent["result"]["message"] == "The request is invalid."
        assert result.structuredContent["result"]["correlationId"]
        assert "extra" not in result.content[0].text


@pytest.mark.unit
class TestQueryToolStrategySchema:
    """``strategy`` must reach the published tool schema as an optional enum, not a bare ``str``."""

    def test_the_strategy_description_names_every_accepted_value(self):
        # Agents read the docstring as the parameter's description; a value it omits is one they won't pick.
        import inspect
        import typing

        from coa_mcp import server as server_mod

        doc = inspect.getdoc(server_mod.query) or ""
        described = doc.split("strategy:", 1)[1].split("dimensions:", 1)[0]
        for value in typing.get_args(server_mod.QueryStrategyLiteral):
            assert f"``{value}``" in described, value

    @pytest.mark.asyncio
    async def test_strategy_is_an_optional_enum_in_the_tool_schema(self):
        tools = await server.mcp.list_tools()
        query_tool = next(t for t in tools if t.name == "query")
        schema = query_tool.inputSchema

        assert "strategy" not in schema.get("required", [])

        prop = schema["properties"]["strategy"]
        enum_values = next(
            (branch["enum"] for branch in prop["anyOf"] if "enum" in branch),
            None,
        )
        assert enum_values is not None, f"strategy is not an enum in the schema: {prop}"
        assert set(enum_values) == {
            "best",
            "ontop",
            "nl_to_sql",
            "ontop_first",
            "nl_to_sql_first",
            "deep-reasoning",
            "nl_to_sparql",
        }

    @pytest.mark.asyncio
    async def test_include_debug_info_is_an_optional_strict_bool_on_by_default(self):
        tools = await server.mcp.list_tools()
        schema = next(t for t in tools if t.name == "query").inputSchema
        assert "includeDebugInfo" not in schema.get("required", [])
        prop = schema["properties"]["includeDebugInfo"]
        assert {b.get("type") for b in prop["anyOf"]} == {"boolean", "null"} and prop.get("default") is True

    @pytest.mark.parametrize("bad", ["true", "false", "yes", 1, 0])
    @pytest.mark.asyncio
    async def test_include_debug_info_non_bool_refused_at_the_tool_boundary(self, monkeypatch, _local_dev, bad):
        """Lax validation would coerce these to a bool; the tool refuses them before running."""
        called = False

        async def fake_delegate(*args, **kwargs):
            nonlocal called
            called = True
            return {"result": {}}

        monkeypatch.setattr(server.execution, "execute_query", fake_delegate)
        with pytest.raises(ToolError, match="includeDebugInfo"):
            await server.mcp.call_tool("query", {"query": "q", "namespaceId": "sales", "includeDebugInfo": bad})
        assert called is False


@pytest.mark.unit
class TestWithholdSchemaFieldsHelper:
    """_withhold_schema_fields — whole-field, shape-preserving withhold."""

    def test_list_field_becomes_empty_list(self):
        out = server._withhold_schema_fields(
            {"entities": [{"uri": "x", "label": "Acme"}], "relationships": [{"a": 1}], "trace": ["t"]},
            server._GRAPH_TRAVERSAL_SCHEMA_KEYS,
        )
        assert out["entities"] == []
        assert out["relationships"] == []
        # Non-schema field is untouched (shape preserved for the client).
        assert out["trace"] == ["t"]

    def test_string_field_becomes_empty_string(self):
        out = server._withhold_schema_fields(
            {"sparqlQuery": "SELECT ?x WHERE { ?x a :Customer }", "confidence": {"score": 0.9}},
            server._TRANSLATE_SPARQL_SCHEMA_KEYS,
        )
        assert out["sparqlQuery"] == ""
        assert out["confidence"] == {"score": 0.9}

    def test_absent_key_is_noop(self):
        out = server._withhold_schema_fields({"confidence": {"score": 0.1}}, server._TRANSLATE_SPARQL_SCHEMA_KEYS)
        assert out == {"confidence": {"score": 0.1}}


@pytest.mark.unit
class TestCallerCanViewOntologyWiring:
    """Real profile -> suppression-gate mapping; the tests below stub the gate."""

    @pytest.mark.parametrize(
        ("visibility", "expected"),
        [
            ({"viewSource": True, "viewOntology": True}, True),
            ({"viewSource": True, "viewOntology": False}, False),
            ({}, False),
        ],
    )
    def test_reads_view_ontology_from_resolved_profile(self, visibility, expected):
        from coa_mcp.auth.grant_resolver import ResolvedProfile

        profile = ResolvedProfile(
            namespace="sales",
            user_id="owner@example.com",
            resource_roles=[{"role": "namespace-owner", "resourceUID": "sales"}],
            schema_visibility=visibility,
        ).to_profile_dict()
        assert server._caller_can_view_ontology(profile) is expected

    def test_schema_visibility_is_not_forwarded_to_the_context_manager(self):
        from coa_mcp.tools.execution import _build_cm_profile

        cm_profile = _build_cm_profile(
            {"userId": "u", "namespace": "sales", "schemaVisibility": {"viewOntology": True}}
        )
        assert "schemaVisibility" not in cm_profile


@pytest.mark.unit
class TestSchemaBlindOutputSuppression:
    """End-to-end gate: the two working tools RUN for a schema-blind caller but
    their schema-bearing fields are withheld unless the caller holds viewOntology.

    Drives the real handlers with auth ENABLED, stubbing the auth/profile resolve,
    token extraction, CM client and backend delegate, and toggling only the
    viewOntology probe (_caller_can_view_ontology) to prove it is the deciding gate.
    """

    def _stub_auth(self, monkeypatch, can_view_ontology: bool):
        monkeypatch.setattr(server.config, "auth_enabled", True)

        async def fake_resolve(namespace_id, ctx, cedar_action=None):
            return (
                server.CallerIdentity(
                    user_id="analyst", agent_id=None, namespaces=[namespace_id], roles=["data-analyst"], raw_claims={}
                ),
                {"userId": "analyst", "globalRoles": ["data-analyst"], "resourceRoles": [], "namespace": namespace_id},
            )

        monkeypatch.setattr(server, "_resolve_caller_and_profile", fake_resolve)
        monkeypatch.setattr(server, "_extract_bearer_token", lambda ctx: "tok")
        monkeypatch.setattr(server, "_get_cm_client", lambda: object())
        monkeypatch.setattr(server, "_caller_can_view_ontology", lambda profile: can_view_ontology)

    @pytest.mark.asyncio
    async def test_translate_sparql_withheld_without_view_ontology(self, monkeypatch):
        self._stub_auth(monkeypatch, can_view_ontology=False)

        async def fake_delegate(cm, text, ns, profile, token, **kwargs):
            return {"sparqlQuery": "SELECT ?x WHERE { ?x a :Customer }", "confidence": {"score": 0.9}}

        monkeypatch.setattr(server.execution, "execute_translate_sparql", fake_delegate)
        parsed = _payload(await server.translate_sparql(None, "revenue", "sales"))
        # Tool ran (confidence present) but the schema-bearing SPARQL is withheld.
        assert parsed["sparqlQuery"] == ""
        assert parsed["confidence"] == {"score": 0.9}

    @pytest.mark.asyncio
    async def test_translate_sparql_returned_with_view_ontology(self, monkeypatch):
        self._stub_auth(monkeypatch, can_view_ontology=True)

        async def fake_delegate(cm, text, ns, profile, token, **kwargs):
            return {"sparqlQuery": "SELECT ?x WHERE { ?x a :Customer }", "confidence": {"score": 0.9}}

        monkeypatch.setattr(server.execution, "execute_translate_sparql", fake_delegate)
        parsed = _payload(await server.translate_sparql(None, "revenue", "sales"))
        assert parsed["sparqlQuery"] == "SELECT ?x WHERE { ?x a :Customer }"

    @pytest.mark.asyncio
    async def test_graph_traversal_withheld_without_view_ontology(self, monkeypatch):
        self._stub_auth(monkeypatch, can_view_ontology=False)

        async def fake_delegate(cm, start_uri, ns, profile, token, **kwargs):
            return {
                "entities": [{"uri": "urn:c:1", "label": "Acme Corp", "type": ":Customer"}],
                "relationships": [{"sourceUri": "urn:c:1", "targetUri": "urn:o:1", "predicate": ":placedOrder"}],
                "trace": ["step"],
            }

        monkeypatch.setattr(server.execution, "execute_graph_traversal", fake_delegate)
        parsed = _payload(await server.graph_traversal(None, "urn:c:1", "sales"))
        # Tool ran (trace present) but entity/relationship schema is withheld.
        assert parsed["entities"] == []
        assert parsed["relationships"] == []
        assert parsed["trace"] == ["step"]
        assert parsed["state"] == "OK"

    @pytest.mark.asyncio
    async def test_graph_traversal_returned_with_view_ontology(self, monkeypatch):
        self._stub_auth(monkeypatch, can_view_ontology=True)

        async def fake_delegate(cm, start_uri, ns, profile, token, **kwargs):
            return {
                "entities": [{"uri": "urn:c:1", "label": "Acme Corp"}],
                "relationships": [{"sourceUri": "urn:c:1", "targetUri": "urn:o:1"}],
                "trace": [],
            }

        monkeypatch.setattr(server.execution, "execute_graph_traversal", fake_delegate)
        parsed = _payload(await server.graph_traversal(None, "urn:c:1", "sales"))
        assert parsed["entities"][0]["label"] == "Acme Corp"
        assert len(parsed["relationships"]) == 1

    @pytest.mark.asyncio
    async def test_auth_disabled_keeps_fields_without_view_ontology(self, monkeypatch):
        # Local dev (auth disabled) is exempt from suppression even when the probe
        # would deny; the probe must not even be consulted.
        self._stub_auth(monkeypatch, can_view_ontology=False)
        monkeypatch.setattr(server.config, "auth_enabled", False)
        probed: list[dict] = []
        monkeypatch.setattr(server, "_caller_can_view_ontology", lambda profile: probed.append(profile) or False)

        async def fake_sparql(cm, text, ns, profile, token, **kwargs):
            return {"sparqlQuery": "SELECT ?x WHERE { ?x a :Customer }", "confidence": {"score": 0.9}}

        async def fake_traverse(cm, start_uri, ns, profile, token, **kwargs):
            return {"entities": [{"uri": "urn:c:1", "label": "Acme Corp"}], "relationships": [{"p": 1}], "trace": []}

        monkeypatch.setattr(server.execution, "execute_translate_sparql", fake_sparql)
        monkeypatch.setattr(server.execution, "execute_graph_traversal", fake_traverse)
        sparql = _payload(await server.translate_sparql(None, "revenue", "sales"))
        graph = _payload(await server.graph_traversal(None, "urn:c:1", "sales"))
        assert sparql["sparqlQuery"] == "SELECT ?x WHERE { ?x a :Customer }"
        assert graph["entities"][0]["label"] == "Acme Corp" and graph["relationships"] == [{"p": 1}]
        assert probed == []


# ── Context Manager runtime session affinity ──────────────────────────


def _session_ctx(headers: dict[str, str]) -> _FakeCtx:
    """Fake context carrying the given inbound request headers."""
    ctx = _FakeCtx(None)
    ctx.request_context = _FakeRequestContext(_FakeRequest(headers))
    return ctx


@pytest.mark.unit
class TestCmRuntimeSessionId:
    """Execution tools pin each MCP session to one Context Manager runtime session."""

    @pytest.fixture
    def captured(self, monkeypatch, _local_dev) -> list[str | None]:
        seen: list[str | None] = []

        async def fake_query(cm, query_text, ns, profile, token, **kwargs):
            seen.append(kwargs.get("runtime_session_id"))
            return {"result": {"tier": 1}}

        async def fake_sparql(cm, text, ns, profile, token, **kwargs):
            seen.append(kwargs.get("runtime_session_id"))
            return {"sparqlQuery": "", "confidence": {}}

        async def fake_rag(cm, text, ns, profile, token, **kwargs):
            seen.append(kwargs.get("runtime_session_id"))
            return {"chunks": []}

        async def fake_traverse(cm, start_uri, ns, profile, token, **kwargs):
            seen.append(kwargs.get("runtime_session_id"))
            return {"entities": [], "relationships": [], "trace": []}

        monkeypatch.setattr(server.execution, "execute_query", fake_query)
        monkeypatch.setattr(server.execution, "execute_translate_sparql", fake_sparql)
        monkeypatch.setattr(server.execution, "execute_rag_retrieval", fake_rag)
        monkeypatch.setattr(server.execution, "execute_graph_traversal", fake_traverse)
        return seen

    @pytest.mark.asyncio
    async def test_cm_runtime_session_id_stable_within_mcp_session(self, captured):
        ctx = _session_ctx({"mcp-session-id": "mcp-session-aaaa"})
        await server.query(ctx, "revenue?", "sales")
        await server.query(ctx, "orders?", "sales")
        await server.translate_sparql(ctx, "revenue?", "sales")
        await server.rag_retrieval(ctx, "revenue?", "sales")
        await server.graph_traversal(ctx, "urn:c:1", "sales")

        assert len(set(captured)) == 1
        session_id = captured[0]
        assert session_id is not None and len(session_id) >= 33
        # The MCP session id is hashed, not forwarded verbatim.
        assert "mcp-session-aaaa" not in session_id

    @pytest.mark.asyncio
    async def test_cm_runtime_session_id_differs_across_mcp_sessions(self, captured):
        await server.query(_session_ctx({"mcp-session-id": "mcp-session-aaaa"}), "q", "sales")
        await server.query(_session_ctx({"mcp-session-id": "mcp-session-bbbb"}), "q", "sales")
        assert captured[0] != captured[1]

    @pytest.mark.asyncio
    async def test_cm_runtime_session_id_same_mcp_session_ignores_namespace(self, captured):
        ctx = _session_ctx({"mcp-session-id": "mcp-session-aaaa"})
        await server.query(ctx, "q", "sales")
        await server.query(ctx, "q", "hr")
        assert captured[0] == captured[1]

    @pytest.mark.asyncio
    async def test_cm_runtime_session_id_reads_agentcore_runtime_header(self, captured):
        await server.query(_session_ctx({"x-amzn-bedrock-agentcore-runtime-session-id": "rt-1"}), "q", "sales")
        await server.query(_session_ctx({"mcp-session-id": "rt-1"}), "q", "sales")
        assert captured[0] == captured[1]

    @pytest.mark.asyncio
    async def test_cm_runtime_session_id_without_mcp_session_falls_back_per_namespace(self, captured):
        await server.query(None, "q", "sales")
        await server.query(_session_ctx({}), "q", "sales")
        await server.query(None, "q", "hr")
        assert captured[0] is not None
        assert captured[0] == captured[1]
        assert captured[0] != captured[2]

    @pytest.mark.asyncio
    async def test_cm_runtime_session_id_caller_scope_ignores_mcp_session(self, monkeypatch, captured):
        monkeypatch.setattr(server.config, "cm_session_scope", "caller")
        await server.query(_session_ctx({"mcp-session-id": "mcp-session-aaaa"}), "q", "sales")
        await server.query(_session_ctx({"mcp-session-id": "mcp-session-bbbb"}), "q", "sales")
        assert captured[0] == captured[1]

    def test_cm_runtime_session_id_never_shared_across_users(self):
        ctx = _session_ctx({"mcp-session-id": "mcp-session-aaaa"})

        def caller(user_id: str) -> server.CallerIdentity:
            return server.CallerIdentity(user_id=user_id, agent_id=None, namespaces=[], roles=[], raw_claims={})

        assert server._cm_runtime_session_id(ctx, caller("alice"), "sales") != server._cm_runtime_session_id(
            ctx, caller("bob"), "sales"
        )

    def test_mcp_session_id_unreadable_context_returns_none(self):
        assert server._mcp_session_id(_BadCtx()) is None
        assert server._mcp_session_id(None) is None


# ── CM transport failures surface through the tool error mapping ──────


@pytest.mark.unit
class TestCmTransportErrorsMapped:
    """Client-side CM failures become bounded semantic errors."""

    @pytest.fixture
    def cm_client(self, monkeypatch, _local_dev):
        from unittest.mock import AsyncMock

        from coa_mcp.clients import context_manager

        monkeypatch.setattr(context_manager.asyncio, "sleep", AsyncMock())
        client = context_manager.ContextManagerClient(
            runtime_arn="arn:aws:bedrock-agentcore:us-east-1:123:runtime/cm-abc", region="us-east-1"
        )
        monkeypatch.setattr(server, "_get_cm_client", lambda: client)
        return client

    @staticmethod
    def _patch_sse(monkeypatch, *, status_code: int = 200, body: bytes = b"", exc: Exception | None = None):
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock, MagicMock

        @asynccontextmanager
        async def fake_aconnect_sse(*args, **kwargs):
            if exc is not None:
                raise exc
            event_source = MagicMock()
            event_source.response.status_code = status_code
            event_source.response.aread = AsyncMock(return_value=body)
            yield event_source

        monkeypatch.setattr("coa_mcp.clients.context_manager.aconnect_sse", fake_aconnect_sse)

    @pytest.mark.asyncio
    async def test_query_cm_http_error_maps_to_status_code(self, monkeypatch, cm_client):
        self._patch_sse(monkeypatch, status_code=403, body=b"Forbidden")
        result = await server.query(None, "q", "sales")
        assert result.structuredContent["result"]["code"] == "NAMESPACE_UNAVAILABLE"
        assert "Forbidden" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_query_cm_timeout_maps_to_504(self, monkeypatch, cm_client):
        import httpx

        self._patch_sse(monkeypatch, exc=httpx.ReadTimeout("slow"))
        result = await server.query(None, "q", "sales")
        assert result.structuredContent["result"]["code"] == "SERVICE_UNAVAILABLE"
        assert "slow" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_query_cm_transport_error_maps_to_502(self, monkeypatch, cm_client):
        import httpx

        self._patch_sse(monkeypatch, exc=httpx.ConnectError("no route"))
        result = await server.query(None, "q", "sales")
        assert result.structuredContent["result"]["code"] == "SERVICE_UNAVAILABLE"
        assert "no route" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_query_cm_session_conflict_exhausted_maps_to_409(self, monkeypatch, cm_client):
        self._patch_sse(monkeypatch, status_code=409, body=b'{"message":"Session operation in progress, please retry"}')
        result = await server.query(None, "q", "sales")
        assert result.structuredContent["result"]["code"] == "SERVICE_UNAVAILABLE"
        assert "retry" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_other_execution_tools_map_cm_transport_errors(self, monkeypatch, cm_client):
        import httpx

        self._patch_sse(monkeypatch, exc=httpx.ReadTimeout("slow"))
        for result in (
            await server.translate_sparql(None, "q", "sales"),
            await server.rag_retrieval(None, "q", "sales"),
            await server.graph_traversal(None, "urn:c:1", "sales"),
        ):
            assert result.structuredContent["result"]["code"] == "SERVICE_UNAVAILABLE"
            assert "slow" not in result.content[0].text


@pytest.mark.unit
class TestQueryToolNullDebugInfo:
    """A client that sends ``null`` for an optional argument gets the default, not a validation error."""

    @pytest.mark.asyncio
    async def test_null_reaches_the_tool_and_means_the_default(self, monkeypatch, _local_dev):
        captured: dict = {}

        async def fake_delegate(cm, query_text, ns, profile, token, **kw):
            captured.update(kw)
            return {"result": {}}

        monkeypatch.setattr(server.execution, "execute_query", fake_delegate)
        await server.mcp.call_tool("query", {"query": "q", "namespaceId": "sales", "includeDebugInfo": None})
        assert captured["include_debug_info"] is True
