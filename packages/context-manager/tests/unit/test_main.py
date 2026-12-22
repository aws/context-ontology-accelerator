# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"Unit tests for Context Manager entrypoint logic."

from __future__ import annotations

import ast
import importlib.util
import inspect
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_serve.config import ServiceConfig
from coa_serve.main import _authorize_namespace_access as _REAL_ADMISSION_GATE
from coa_serve.models import ConfidenceScore, InvokeRequest, InvokeResponse, QueryResult, TraceStep
from coa_serve.orchestrator import Orchestrator
from coa_serve.schema_visibility import FULL_VISIBILITY, SchemaVisibility

pytestmark = pytest.mark.unit

HAS_AGENTCORE = importlib.util.find_spec("bedrock_agentcore") is not None

agentcore_required = pytest.mark.skipif(not HAS_AGENTCORE, reason="bedrock_agentcore SDK not installed")


_SERVE_SMITHY = Path(__file__).resolve().parents[4] / "models" / "src" / "main" / "smithy" / "serve.smithy"


def _smithy_operation(operation: str) -> str:
    op = re.search(rf"operation {operation} \{{(.*?)\n\}}", _SERVE_SMITHY.read_text(), re.DOTALL)
    assert op, f"operation {operation} not found in serve.smithy"
    return op.group(1)


def _smithy_member_range(operation: str, member: str) -> tuple[int, int]:
    declared = re.search(rf"@range\(min:\s*(\d+),\s*max:\s*(\d+)\)\s*{member}:", _smithy_operation(operation))
    assert declared, f"{operation}.{member} @range not found"
    return int(declared.group(1)), int(declared.group(2))


async def _invoke_collect(payload, context=None):
    """Helper: collect all yielded items from the async generator entrypoint."""
    from coa_serve.main import invoke

    results = []
    async for item in invoke(payload, context):
        results.append(item)
    return results[0] if len(results) == 1 else results


@pytest.fixture(autouse=True)
def _bypass_namespace_admission():
    """Patch the Cedar admission gate to ALLOW with no pre-resolved profile.

    ``TestNamespaceAdmissionGate`` restores the real gate.
    """
    with patch("coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=(None, None)):
        yield


@pytest.fixture
def config():
    return ServiceConfig(
        guardrail_id="test-guardrail",
        vkg_endpoint="http://vkg.local:8080",
        neptune_endpoint="",
        opensearch_endpoint="",
        bedrock_model_id="test-model",
        router_model_id="test-router-model",
        bedrock_region="us-east-1",
        data_sources_table="",
        metric_definitions_table="",
        memory_id="test-memory",
        session_metadata_table="test-session-metadata",
    )


@pytest.fixture
def orchestrator():
    from coa_serve.tier1.metric_resolver import MetricMatch
    from coa_serve.tier2.strategy import StrategyOption, StructuredQueryTier
    from coa_serve.tier3.knowledge_retriever import Tier3Result

    metric_resolver = AsyncMock()
    metric_resolver.match.return_value = MetricMatch(found=False)

    mock_strategy = MagicMock()
    mock_strategy.name = StrategyOption.ONTOP
    mock_strategy.resolve = AsyncMock(return_value=None)
    structured_query_tier = StructuredQueryTier(strategies=[mock_strategy])

    knowledge_retriever = AsyncMock()
    knowledge_retriever.lexical_enabled = False
    knowledge_retriever.resolve.return_value = Tier3Result(
        synthesized_answer="stub",
        supporting_content=(),
        graph_context=(),
        confidence=0.5,
        trace_steps=({"step": "stub", "status": "success", "durationMs": 0},),
    )
    return Orchestrator(
        metric_resolver=metric_resolver,
        knowledge_retriever=knowledge_retriever,
        structured_query_tier=structured_query_tier,
    )


class TestInvokeEntrypoint:
    """Test the invoke logic independent of AgentCore transport."""

    async def test_valid_payload_returns_response(self, orchestrator):
        request = InvokeRequest(query="What is revenue?", namespace="demo")
        response = await orchestrator.resolve(request)

        assert isinstance(response, InvokeResponse)
        assert response.result.tier == 3  # falls through to tier3 with stub resolvers
        assert response.result.metadata["namespace"] == "demo"

    async def test_response_includes_trace(self, orchestrator):
        request = InvokeRequest(query="test", namespace="ns1")
        response = await orchestrator.resolve(request)

        assert "t1.metric_match" in [s.step for s in response.result.trace]

    async def test_response_serialization(self, orchestrator):
        request = InvokeRequest(query="test", namespace="demo")
        response = await orchestrator.resolve(request)

        serialized = response.model_dump(by_alias=True, exclude_none=True)
        assert "result" in serialized
        assert "confidence" in serialized["result"]
        assert "score" in serialized["result"]["confidence"]

    async def test_query_max_length_enforced(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            InvokeRequest(query="x" * 4001, namespace="demo")

    async def test_empty_query_rejected(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            InvokeRequest(query="", namespace="demo")

    async def test_whitespace_only_query_rejected(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            InvokeRequest(query=" ", namespace="demo")

    async def test_missing_namespace_rejected(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            InvokeRequest(query="test")

    async def test_invalid_namespace_rejected(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            InvokeRequest(query="test", namespace="bad namespace!")


class TestInvokePayloadParsing:
    """Test that raw payload dicts are correctly parsed into InvokeRequest."""

    def test_minimal_payload(self):
        payload = {"query": "What is revenue?", "namespace": "demo"}
        request = InvokeRequest(**payload)
        assert request.query == "What is revenue?"
        assert request.namespace == "demo"
        assert request.profile == {}
        assert request.options == {}

    def test_full_payload(self):
        payload = {
            "query": "test",
            "namespace": "ns1",
            "profile": {"user_id": "u1", "role": "analyst"},
            "options": {"tierOverride": 1, "maxResults": 500},
        }
        request = InvokeRequest(**payload)
        assert request.profile["user_id"] == "u1"
        assert request.options["tierOverride"] == 1


@agentcore_required
class TestInvokeFunction:
    """Test the actual invoke() function end-to-end with mocked config."""

    @pytest.fixture(autouse=True)
    def reset_main_state(self):
        """Reset module-level state between tests that call invoke()."""
        import coa_serve.main as main_mod

        main_mod._config = None
        main_mod._orchestrator = None
        main_mod._sources_registry = None
        yield
        main_mod._config = None
        main_mod._orchestrator = None
        main_mod._sources_registry = None

    @pytest.fixture
    def stub_orchestrator(self):
        """Pre-configured mock orchestrator that returns a valid Tier-2 response."""
        import coa_serve.main as main_mod

        mock_orch = MagicMock()
        mock_orch.resolve = AsyncMock(
            return_value=InvokeResponse(
                result=QueryResult(
                    tier=2,
                    confidence=ConfidenceScore(score=0.9, rationale="ok"),
                    trace=[TraceStep(step="s", status="success", duration_ms=0)],
                    metadata={},
                ),
            )
        )
        main_mod._orchestrator = mock_orch
        return mock_orch

    @patch("coa_serve.main._ensure_initialized")
    async def test_invoke_propagates_caller_request_id(self, mock_init, config):
        import coa_serve.main as main_mod

        mock_orch = MagicMock()
        mock_orch.resolve = AsyncMock(
            return_value=InvokeResponse(
                result=QueryResult(
                    tier=3,
                    confidence=ConfidenceScore(score=0.5, rationale="stub"),
                    trace=[TraceStep(step="s", status="success", duration_ms=0)],
                    metadata={},
                ),
            )
        )
        main_mod._orchestrator = mock_orch
        mock_init.return_value = None

        result = await _invoke_collect(
            {
                "query": "test",
                "namespace": "demo",
                "requestId": "caller-req-123",
            }
        )

        assert result["requestId"] == "caller-req-123"

    @patch("coa_serve.main._ensure_initialized")
    async def test_invoke_generates_request_id_when_missing(self, mock_init, config):
        import coa_serve.main as main_mod

        mock_orch = MagicMock()
        mock_orch.resolve = AsyncMock(
            return_value=InvokeResponse(
                result=QueryResult(
                    tier=3,
                    confidence=ConfidenceScore(score=0.5, rationale="stub"),
                    trace=[TraceStep(step="s", status="success", duration_ms=0)],
                    metadata={},
                ),
            )
        )
        main_mod._orchestrator = mock_orch
        mock_init.return_value = None

        result = await _invoke_collect({"query": "test", "namespace": "demo"})

        assert "requestId" in result
        assert len(result["requestId"]) > 0

    @patch("coa_serve.main._ensure_initialized")
    async def test_invoke_invalid_payload_returns_400(self, mock_init, config):
        mock_init.return_value = None
        import coa_serve.main as main_mod

        main_mod._orchestrator = MagicMock()

        result = await _invoke_collect({"query": "", "namespace": ""})

        assert result["statusCode"] == 400
        assert result["error"] == "ValidationError"
        assert result["message"].startswith("Invalid request payload: ")
        assert "details" in result
        assert "requestId" in result

    @pytest.mark.parametrize(
        ("options", "field"),
        [({"mode": "fast"}, "options.mode"), ({"allowClarification": "false"}, "options.allowClarification")],
    )
    @patch("coa_serve.main._ensure_initialized")
    async def test_an_invalid_option_is_named_without_its_value(self, mock_init, config, options, field):
        mock_init.return_value = None
        import coa_serve.main as main_mod

        main_mod._orchestrator = MagicMock()
        result = await _invoke_collect({"query": "q", "namespace": "ns", "options": options})
        assert result["statusCode"] == 400
        assert result["message"] == f"Invalid request payload: {field}"
        assert "fast" not in result["message"] and "'false'" not in result["message"]

    @pytest.mark.parametrize("session_id", ["x" * 129, "a/b", "", "-lead", 42])
    @patch("coa_serve.main._ensure_initialized")
    async def test_a_malformed_session_id_is_a_400(self, mock_init, config, session_id):
        mock_init.return_value = None
        import coa_serve.main as main_mod

        main_mod._orchestrator = MagicMock()
        result = await _invoke_collect({"query": "q", "namespace": "ns", "sessionId": session_id})
        assert result["statusCode"] == 400
        assert result["details"] == [{"field": "sessionId", "type": "pattern_mismatch"}]

    @pytest.mark.parametrize("action", [None, "translate", "kbSearch"])
    @pytest.mark.parametrize("query", [42, "x" * 4001])
    @patch("coa_serve.main._ensure_initialized")
    async def test_query_boundary_rejects_before_namespace_or_action_backend(
        self, mock_init, action, query, stub_orchestrator
    ):
        mock_init.return_value = None
        import coa_serve.main as main_mod

        registry = MagicMock()
        registry.namespace_exists = AsyncMock(return_value=True)
        main_mod._sources_registry = registry
        payload = {"query": query, "namespace": "demo"}
        if action is not None:
            payload["action"] = action

        result = await _invoke_collect(payload)

        assert result["statusCode"] == 400
        assert result["error"] == "ValidationError"
        registry.namespace_exists.assert_not_called()
        stub_orchestrator.resolve.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    async def test_invoke_namespace_with_trailing_newline_rejected_before_existence_lookup(self, mock_init, config):
        """`$` also matches before a final newline, so "demo\\n" passed a `.match` pre-gate and ended as a 404."""
        mock_init.return_value = None
        import coa_serve.main as main_mod

        main_mod._orchestrator = MagicMock()
        registry = MagicMock()
        registry.namespace_exists = AsyncMock(return_value=False)
        main_mod._sources_registry = registry

        result = await _invoke_collect({"query": "test", "namespace": "demo\n"})

        assert result["statusCode"] == 400
        assert result["error"] == "ValidationError"
        registry.namespace_exists.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    async def test_invoke_malformed_namespace_rejected_before_existence_lookup(self, mock_init, config):
        """Path-traversal / special-char namespaces must return 400, never fall through
        to the namespace_exists 404 gate — otherwise callers can't distinguish "bad
        input" from "unknown namespace" and validation tests break.
        """
        mock_init.return_value = None
        import coa_serve.main as main_mod

        main_mod._orchestrator = MagicMock()
        registry = MagicMock()
        registry.namespace_exists = AsyncMock(return_value=False)
        main_mod._sources_registry = registry

        result = await _invoke_collect({"query": "test", "namespace": "../../etc/passwd"})

        assert result["statusCode"] == 400
        assert result["error"] == "ValidationError"
        registry.namespace_exists.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    async def test_indeterminate_existence_fails_closed_when_table_configured(self, mock_init, config):
        """A lookup error (None) with the namespaces table configured must fail
        CLOSED — never dispatch a query against a namespace we could not verify.
        """
        mock_init.return_value = None
        import coa_serve.main as main_mod

        orch = MagicMock()
        orch.resolve = AsyncMock()
        main_mod._orchestrator = orch
        registry = MagicMock()
        registry.namespace_exists = AsyncMock(return_value=None)
        registry.namespaces_configured = True
        main_mod._sources_registry = registry

        result = await _invoke_collect({"query": "test", "namespace": "demo"})

        assert result["statusCode"] == 502
        orch.resolve.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    async def test_indeterminate_existence_proceeds_when_table_unconfigured(self, mock_init, config):
        """The counterpart: no namespaces table (feature absent) → None means
        "cannot check", not an error, so the request must still proceed.
        """
        mock_init.return_value = None
        import coa_serve.main as main_mod

        orch = MagicMock()
        orch.resolve = AsyncMock(
            return_value=InvokeResponse(
                result=QueryResult(
                    tier=3,
                    confidence=ConfidenceScore(score=0.5, rationale="ok"),
                    trace=[TraceStep(step="s", status="success", duration_ms=0)],
                    metadata={},
                ),
            )
        )
        main_mod._orchestrator = orch
        registry = MagicMock()
        registry.namespace_exists = AsyncMock(return_value=None)
        registry.namespaces_configured = False
        main_mod._sources_registry = registry

        result = await _invoke_collect({"query": "test", "namespace": "demo"})

        assert result.get("statusCode", 200) not in (404, 502)
        orch.resolve.assert_awaited_once()

    @patch("coa_serve.main._ensure_initialized")
    async def test_namespace_language_is_bound_for_the_readers(self, mock_init, config):
        """The gate resolves the namespace language once; readers see its preference."""
        mock_init.return_value = None
        import coa_serve.main as main_mod
        from coa_serve.namespace_language import current_label_preference

        seen: list[str | None] = []

        async def resolve(*_args, **_kwargs):
            seen.append(current_label_preference().preferred_tag)
            return InvokeResponse(
                result=QueryResult(
                    tier=3,
                    confidence=ConfidenceScore(score=0.5, rationale="ok"),
                    trace=[TraceStep(step="s", status="success", duration_ms=0)],
                    metadata={},
                ),
            )

        orch = MagicMock()
        orch.resolve = AsyncMock(side_effect=resolve)
        main_mod._orchestrator = orch
        registry = MagicMock()
        registry.namespace_exists = AsyncMock(return_value=True)
        registry.namespaces_configured = True
        registry.namespace_language = AsyncMock(return_value="ja")
        main_mod._sources_registry = registry

        await _invoke_collect({"query": "test", "namespace": "demo"})

        registry.namespace_language.assert_awaited_once_with("demo")
        assert seen == ["ja"]

    @patch("coa_serve.main._ensure_initialized")
    async def test_unreadable_namespace_language_fails_closed(self, mock_init, config):
        """A missing or unreadable namespace item must not read as English."""
        mock_init.return_value = None
        import coa_serve.main as main_mod
        from coa_serve.clients.sources_registry import NamespaceLanguageUnavailableError

        orch = MagicMock()
        orch.resolve = AsyncMock()
        main_mod._orchestrator = orch
        registry = MagicMock()
        registry.namespace_exists = AsyncMock(return_value=True)
        registry.namespaces_configured = True
        registry.namespace_language = AsyncMock(side_effect=NamespaceLanguageUnavailableError("gone"))
        main_mod._sources_registry = registry

        result = await _invoke_collect({"query": "test", "namespace": "demo"})

        assert result["statusCode"] == 502
        orch.resolve.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    async def test_invoke_validation_error_does_not_leak_constraints(self, mock_init, config):
        mock_init.return_value = None
        import coa_serve.main as main_mod

        main_mod._orchestrator = MagicMock()

        result = await _invoke_collect({"query": "x", "namespace": "bad namespace!"})

        assert result["statusCode"] == 400
        assert result["error"] == "ValidationError"
        assert "pattern" not in result["message"]
        assert "^[" not in result["message"]  # raw regex must not leak

    @patch("coa_serve.main.load_config")
    async def test_invoke_orchestrator_exception_returns_500(self, mock_load_config, config):
        mock_load_config.return_value = config
        import coa_serve.main as main_mod

        main_mod._config = config

        mock_orch = MagicMock()
        mock_orch.resolve = AsyncMock(side_effect=RuntimeError("downstream failure"))
        main_mod._orchestrator = mock_orch

        result = await _invoke_collect({"query": "test", "namespace": "demo"})

        assert result["statusCode"] == 500
        assert result["error"] == "InternalError"
        assert "downstream failure" not in result["message"]
        assert "requestId" in result

    @patch("coa_serve.main.load_config")
    async def test_invoke_access_denied_returns_403_no_leak(self, mock_load_config, config):
        from coa_serve.exceptions import AccessDeniedError

        mock_load_config.return_value = config
        import coa_serve.main as main_mod

        main_mod._config = config

        mock_orch = MagicMock()
        mock_orch.resolve = AsyncMock(side_effect=AccessDeniedError("payroll table forbidden"))
        main_mod._orchestrator = mock_orch

        result = await _invoke_collect({"query": "show payroll", "namespace": "demo"})

        assert result["statusCode"] == 403
        assert result["error"] == "AccessDeniedError"
        assert "requestId" in result
        # No leak of the denial reason / table / SQL anywhere in the body.
        body = str(result)
        assert "payroll" not in body
        assert "forbidden" not in body
        assert "SELECT" not in body.upper()

    @patch("coa_serve.main.load_config")
    async def test_invoke_timeout_returns_504(self, mock_load_config, config, monkeypatch):
        import asyncio

        import coa_serve.main as main_mod

        main_mod._config = config
        monkeypatch.setattr(main_mod, "RESOLVE_TIMEOUT_S", 0.01)

        async def slow_resolve(request, **kwargs):
            await asyncio.sleep(1)

        mock_orch = MagicMock()
        mock_orch.resolve = slow_resolve
        main_mod._orchestrator = mock_orch

        result = await _invoke_collect({"query": "test", "namespace": "demo"})

        assert result["statusCode"] == 504
        assert result["error"] == "TimeoutError"

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_invoke_preserves_identity_for_role_resolution(
        self, mock_resolve, mock_init, stub_orchestrator, config
    ):
        """Regression: upstream identity must survive the isolated-action
        strip so the full-query path can resolve roles from userId/groups."""

        mock_init.return_value = None
        mock_resolved = MagicMock()
        mock_resolve.return_value = mock_resolved

        await _invoke_collect(
            {
                "query": "how many orders",
                "namespace": "demo",
                "profile": {
                    "userId": "user@example.com",
                    "groups": ["team-a"],
                    "email": "user@example.com",
                },
            }
        )

        # email="" because there is no JWT on this path — profile.email is
        # attacker-controlled and must NOT be promoted to a grant lookup key.
        mock_resolve.assert_called_once_with("user@example.com", ["team-a"], namespace="demo", email="")
        mock_resolved.inject_into.assert_called_once()

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_invoke_strips_injectable_roles_before_orchestrator(
        self, mock_resolve, mock_init, stub_orchestrator, config
    ):
        """Verify client-supplied globalRoles/resourceRoles are stripped and don't
        reach the orchestrator — even though identity fields are preserved."""

        mock_init.return_value = None
        mock_resolved = MagicMock()
        mock_resolve.return_value = mock_resolved

        await _invoke_collect(
            {
                "query": "test",
                "namespace": "demo",
                "profile": {
                    "userId": "attacker@example.com",
                    "groups": ["team-a"],
                    "globalRoles": ["platform-admin"],
                    "resourceRoles": [{"role": "namespace-owner", "resourceUID": "demo"}],
                    "tableAllowlist": ["*"],
                    "columnDenylist": {},
                },
            }
        )

        request_arg = stub_orchestrator.resolve.call_args[0][0]
        assert "globalRoles" not in request_arg.profile
        assert "resourceRoles" not in request_arg.profile
        assert "tableAllowlist" not in request_arg.profile
        assert "columnDenylist" not in request_arg.profile

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_invoke_skips_role_resolution_when_no_identity(
        self, mock_resolve, mock_init, stub_orchestrator, config
    ):
        """When profile has no userId/email, resolve_profile must NOT be called."""

        mock_init.return_value = None

        await _invoke_collect({"query": "test", "namespace": "demo", "profile": {}})

        mock_resolve.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_invoke_handles_groups_as_csv_string(self, mock_resolve, mock_init, stub_orchestrator, config):
        """The data-layer may send groups as a comma-separated string — the CM
        must split it before passing to resolve_profile."""

        mock_init.return_value = None
        mock_resolved = MagicMock()
        mock_resolve.return_value = mock_resolved

        await _invoke_collect(
            {
                "query": "test",
                "namespace": "demo",
                "profile": {
                    "userId": "user@example.com",
                    "groups": "team-a, team-b, team-c",
                },
            }
        )

        mock_resolve.assert_called_once_with(
            "user@example.com", ["team-a", "team-b", "team-c"], namespace="demo", email=""
        )

    @patch("coa_serve.main.extract_jwt_identity")
    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_invoke_threads_jwt_email_when_sub_differs(
        self, mock_resolve, mock_init, mock_jwt, stub_orchestrator, config
    ):
        """Cognito issues a UUID 'sub' while grants are keyed by email. The JWT
        email must be threaded to resolve_profile so the email-keyed grant is
        still found — otherwise Cedar fails closed on a legitimately granted user.
        """

        mock_init.return_value = None
        mock_resolved = MagicMock()
        mock_resolve.return_value = mock_resolved
        # (sub, email, groups) as returned from a validated Cognito JWT
        mock_jwt.return_value = ("9f8e7d6c-1234-4abc-9def-0123456789ab", "user@example.com", ["team-a"])

        await _invoke_collect({"query": "how many orders", "namespace": "demo"}, context=MagicMock())

        mock_resolve.assert_called_once_with(
            "9f8e7d6c-1234-4abc-9def-0123456789ab",
            ["team-a"],
            namespace="demo",
            email="user@example.com",
        )

    @patch("coa_serve.main.extract_jwt_identity")
    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_invoke_ignores_profile_email_when_jwt_present(
        self, mock_resolve, mock_init, mock_jwt, stub_orchestrator, config
    ):
        """The request body is attacker-controlled. A client-supplied profile.email
        must never become the grant lookup key when a validated JWT is present —
        otherwise a caller could impersonate another principal's email grants.
        """

        mock_init.return_value = None
        mock_resolved = MagicMock()
        mock_resolve.return_value = mock_resolved
        mock_jwt.return_value = ("sub-uuid", "real@example.com", [])

        await _invoke_collect(
            {
                "query": "test",
                "namespace": "demo",
                "profile": {"email": "admin@example.com", "userId": "admin@example.com"},
            },
            context=MagicMock(),
        )

        mock_resolve.assert_called_once_with("sub-uuid", [], namespace="demo", email="real@example.com")


@agentcore_required
class TestStreamingSSEMode:
    """Tests for stream: true SSE mode in invoke()."""

    @pytest.fixture(autouse=True)
    def stub_orchestrator(self, config):
        import coa_serve.main as main_mod

        main_mod._config = config
        mock_orch = MagicMock()

        async def mock_resolve(
            request, trace=None, on_token=None, conversation_history=None, deadline=None, authorization=None
        ):
            if trace:
                trace.record(step="t2.sql", status="done", duration_ms=50)
            return InvokeResponse(
                result=QueryResult(
                    tier=2,
                    confidence=ConfidenceScore(score=0.85, rationale="high"),
                    trace=[TraceStep(step="t2.sql", status="done", durationMs=50)],
                    result_rows=[{"col": "val"}],
                ),
                requestId="req-1",
            )

        mock_orch.resolve = mock_resolve
        main_mod._orchestrator = mock_orch
        main_mod._session_manager = None
        main_mod._session_metadata = None
        yield mock_orch

    @patch("coa_serve.main._ensure_initialized")
    async def test_streaming_yields_multiple_events(self, mock_init):
        mock_init.return_value = None

        results = await _invoke_collect({"query": "show revenue", "namespace": "demo", "stream": True})

        assert isinstance(results, list)
        done_events = [e for e in results if isinstance(e, dict) and e.get("type") == "done"]
        assert len(done_events) == 1
        assert done_events[0]["payload"]["result"]["tier"] == 2

    @patch("coa_serve.main._ensure_initialized")
    async def test_streaming_done_has_request_id(self, mock_init):
        mock_init.return_value = None

        results = await _invoke_collect({"query": "test", "namespace": "demo", "stream": True, "requestId": "my-req"})

        assert isinstance(results, list)
        done_events = [e for e in results if isinstance(e, dict) and e.get("type") == "done"]
        assert len(done_events) == 1
        assert done_events[0]["requestId"] == "my-req"

    @patch("coa_serve.main._ensure_initialized")
    async def test_streaming_validation_error_yields_single_dict(self, mock_init):
        mock_init.return_value = None

        result = await _invoke_collect({"query": "", "namespace": "", "stream": True})

        # A typed error event, like every other stream event, naming the field.
        assert isinstance(result, dict)
        assert result["type"] == "error"
        assert result["payload"]["error"] == "ValidationError"
        assert result["payload"]["statusCode"] == 400
        assert result["payload"]["message"] == "Invalid request payload: query"

    @patch("coa_serve.main._ensure_initialized")
    async def test_non_streaming_yields_single_result(self, mock_init):
        mock_init.return_value = None

        result = await _invoke_collect({"query": "show data", "namespace": "demo"})

        assert isinstance(result, dict)
        assert "requestId" in result
        assert result.get("result", {}).get("tier") == 2


@agentcore_required
@pytest.mark.asyncio
class TestStreamingSSETermination:
    """A streaming request always ends with a terminal SSE event (done/error).

    Regression guards for the silent stream cut observed on Tier-3 connection
    drops during the benchmark runs: the client (web app / harness) must receive a
    terminal error event rather than a truncated stream it cannot distinguish
    from an empty success.
    """

    @pytest.fixture(autouse=True)
    def stub(self, config):
        import coa_serve.main as main_mod

        main_mod._config = config
        mock_orch = MagicMock()
        main_mod._orchestrator = mock_orch
        main_mod._session_manager = None
        main_mod._session_metadata = None
        yield mock_orch
        main_mod._config = None
        main_mod._orchestrator = None

    @staticmethod
    def _events(results):
        return results if isinstance(results, list) else [results]

    @patch("coa_serve.main._ensure_initialized")
    async def test_session_setup_failure_yields_terminal_error(self, mock_init):
        """A transient drop while creating/resuming the session (before any event
        is emitted) must yield a terminal error event, not escape the generator."""
        mock_init.return_value = None

        with patch(
            "coa_serve.main._setup_streaming_session",
            AsyncMock(side_effect=RuntimeError("Connection was closed before we received a valid response")),
        ):
            results = await _invoke_collect({"query": "q", "namespace": "demo", "stream": True})

        error_events = [e for e in self._events(results) if isinstance(e, dict) and e.get("type") == "error"]
        assert len(error_events) == 1
        assert error_events[0]["payload"]["statusCode"] == 500

    @patch("coa_serve.main._ensure_initialized")
    async def test_resolve_error_and_failing_trace_flush_still_terminate(self, mock_init, stub):
        """The core silent-cut cause: resolve raises a transient drop AND the
        error-path ``trace.flush()`` also fails. The emitter sentinel must still be
        queued (the ``finally`` in ``_run_resolve``) so the drain loop ends and a
        terminal error event is emitted — instead of awaiting a sentinel that never
        arrives and hanging until the transport idle-times out."""
        import asyncio

        mock_init.return_value = None
        stub.resolve = AsyncMock(side_effect=RuntimeError("Connection was closed"))

        with patch("coa_serve.trace.TraceCollector.flush", AsyncMock(side_effect=RuntimeError("flush boom"))):
            # Wrapped in a timeout so a regression to the hang fails the test
            # fast rather than blocking the suite.
            results = await asyncio.wait_for(
                _invoke_collect({"query": "q", "namespace": "demo", "stream": True}), timeout=5
            )

        error_events = [e for e in self._events(results) if isinstance(e, dict) and e.get("type") == "error"]
        assert len(error_events) == 1
        assert error_events[0]["payload"]["statusCode"] == 500

    @patch("coa_serve.main._ensure_initialized")
    async def test_unforeseen_stream_escape_yields_terminal_error(self, mock_init):
        """Defense in depth: any exception escaping the streaming generator is
        turned into a terminal error event at the invoke boundary."""
        mock_init.return_value = None

        async def _boom(*_a, **_k):
            raise RuntimeError("unforeseen escape")
            yield  # pragma: no cover — makes this an async generator

        with patch("coa_serve.main._handle_streaming_query", _boom):
            results = await _invoke_collect({"query": "q", "namespace": "demo", "stream": True})

        error_events = [e for e in self._events(results) if isinstance(e, dict) and e.get("type") == "error"]
        assert len(error_events) == 1
        assert error_events[0]["payload"]["statusCode"] == 500


class TestRequestIdLogContext:
    """invoke() binds the request id for the resolve path (deep-reasoning stop-signal log)."""

    @pytest.fixture(autouse=True)
    def seen_request_ids(self, config):
        import coa_serve.main as main_mod
        from coa_serve.tier3.agentic.controller import _request_id

        seen: list[str | None] = []

        async def resolve(
            request, trace=None, on_token=None, conversation_history=None, deadline=None, authorization=None
        ):
            # The value the deep_reasoning_stop_signals log line reads.
            seen.append(_request_id())
            return InvokeResponse(
                result=QueryResult(
                    tier=2,
                    confidence=ConfidenceScore(score=0.85, rationale="high"),
                    trace=[TraceStep(step="t2.sql", status="done", durationMs=50)],
                ),
            )

        mock_orch = MagicMock()
        mock_orch.resolve = resolve
        main_mod._config = config
        main_mod._orchestrator = mock_orch
        main_mod._session_manager = None
        main_mod._session_metadata = None
        yield seen
        main_mod._config = None
        main_mod._orchestrator = None

    @pytest.mark.parametrize("stream", [False, True])
    @patch("coa_serve.main._ensure_initialized")
    async def test_resolve_sees_the_request_id_and_it_is_unbound_after(self, mock_init, stream, seen_request_ids):
        import structlog

        mock_init.return_value = None

        await _invoke_collect({"query": "show data", "namespace": "demo", "stream": stream, "requestId": "req-42"})

        assert seen_request_ids == ["req-42"]
        assert "request_id" not in structlog.contextvars.get_contextvars()


@agentcore_required
class TestResolveUserIdPriority:
    """``coa_serve.identity.resolve_user_id`` priority chain, exercised through ``invoke()``."""

    @pytest.fixture(autouse=True)
    def stub_env(self, config):
        import coa_serve.main as main_mod

        main_mod._config = config
        main_mod._orchestrator = MagicMock()
        main_mod._session_manager = MagicMock()  # needed for namespace branch
        yield

    @patch("coa_serve.main._ensure_initialized")
    async def test_jwt_sub_takes_precedence_over_profile_user_id(self, mock_init):
        """A validated JWT sub is authoritative and must OVERRIDE a client-supplied
        profile.userId — a caller must not be able to act as another user by putting a
        different userId in the (unauthenticated) profile. See resolve_user_id: JWT sub >
        JWT email > profile.userId."""
        import coa_serve.main as main_mod
        import jwt as pyjwt

        mock_init.return_value = None
        token = pyjwt.encode({"sub": "jwt-user", "email": "jwt@x.com"}, "s", algorithm="HS256")

        ctx = MagicMock()
        ctx.request_headers = {"authorization": f"Bearer {token}"}

        mock_metadata = MagicMock()
        mock_metadata.get_recent_for_namespace = AsyncMock(return_value=None)
        mock_metadata.get_recent = AsyncMock(return_value=None)
        main_mod._session_metadata = mock_metadata

        await _invoke_collect(
            {
                "action": "getRecentSession",
                "namespace": "ns1",
                "profile": {"userId": "profile-user"},
            },
            context=ctx,
        )

        # Session lookup must use the JWT sub (jwt-user), NOT the spoofable profile userId.
        mock_metadata.get_recent_for_namespace.assert_called_once_with("jwt-user", "ns1")

    @patch("coa_serve.main._ensure_initialized")
    async def test_jwt_used_when_profile_empty(self, mock_init):
        """When profile.userId is empty, fall back to JWT sub."""
        import coa_serve.main as main_mod
        import jwt as pyjwt

        mock_init.return_value = None
        token = pyjwt.encode({"sub": "jwt-fallback", "email": "e@x.com"}, "s", algorithm="HS256")

        ctx = MagicMock()
        ctx.request_headers = {"authorization": f"Bearer {token}"}

        mock_metadata = MagicMock()
        mock_metadata.get_recent_for_namespace = AsyncMock(return_value=None)
        mock_metadata.get_recent = AsyncMock(return_value=None)
        main_mod._session_metadata = mock_metadata

        await _invoke_collect(
            {
                "action": "getRecentSession",
                "namespace": "ns1",
                "profile": {},
            },
            context=ctx,
        )

        mock_metadata.get_recent_for_namespace.assert_called_once_with("jwt-fallback", "ns1")

    @patch("coa_serve.main._ensure_initialized")
    async def test_no_identity_under_the_local_switch_returns_400(self, mock_init):
        """A local run (ALLOW_BODY_IDENTITY on, the unit-test default) with no profile.userId and no JWT
        gets a validation error; with the switch off the entrypoint refuses it first (test_body_identity.py)."""
        mock_init.return_value = None

        result = await _invoke_collect(
            {
                "action": "getRecentSession",
                "namespace": "ns1",
                "profile": {},
            }
        )

        assert result["error"] == "ValidationError"
        assert result["statusCode"] == 400


class TestHandleTranslate:
    """The translate-only handler uses the module-level NL-to-SPARQL instance."""

    async def test_handle_translate_uses_module_level_nl_to_sparql(self):
        from coa_serve.main import _handle_translate

        mock_nl_to_sparql = AsyncMock()
        mock_nl_to_sparql.translate.return_value = MagicMock(
            sparql="SELECT * WHERE { ?s ?p ?o }",
            confidence=0.95,
            trace_steps=[{"step": "test", "status": "success", "durationMs": 10}],
        )

        with patch("coa_serve.main._nl_to_sparql", mock_nl_to_sparql):
            result = await _handle_translate(
                {"query": "Show all entities", "namespace": "test-ns"},
                "req-123",
            )

            assert result["statusCode"] == 200
            assert result["sparqlQuery"] == "SELECT * WHERE { ?s ?p ?o }"
            assert result["confidence"]["score"] == 0.95
            mock_nl_to_sparql.translate.assert_called_once_with("Show all entities", "test-ns")

    async def test_handle_translate_reports_null_ontology_version_by_design(self):
        """Translation never touches the VKG and carries no in-band snapshot
        version, so the response reports null rather than a namespace-level
        approximation."""
        from coa_serve.main import _handle_translate

        mock_nl_to_sparql = AsyncMock()
        mock_nl_to_sparql.translate.return_value = MagicMock(sparql="SELECT 1", confidence=0.9, trace_steps=[])

        with patch("coa_serve.main._nl_to_sparql", mock_nl_to_sparql):
            result = await _handle_translate({"query": "q", "namespace": "test-ns"}, "req-1")

        assert result["statusCode"] == 200
        assert result["ontologyVersion"] is None

    @pytest.mark.parametrize("query", [42, "x" * 4001])
    async def test_handle_translate_rejects_invalid_query_before_translation(self, query):
        from coa_serve.main import _handle_translate

        mock_nl_to_sparql = AsyncMock()
        with patch("coa_serve.main._nl_to_sparql", mock_nl_to_sparql):
            result = await _handle_translate({"query": query, "namespace": "test-ns"}, "req-invalid")

        assert result["statusCode"] == 400
        mock_nl_to_sparql.translate.assert_not_called()

    async def test_handle_translate_none_raises_clean_error(self):
        from coa_serve.exceptions import QueryTranslationError
        from coa_serve.main import _handle_translate

        with (
            patch("coa_serve.main._nl_to_sparql", None),
            pytest.raises(QueryTranslationError, match="Translation failed"),
        ):
            await _handle_translate(
                {"query": "test query", "namespace": "test-ns"},
                "req-456",
            )

    @pytest.mark.parametrize("empty_sparql", [None, ""])
    async def test_handle_translate_without_sparql_is_an_empty_result_not_a_rejection(self, empty_sparql):
        """A valid question the translator cannot turn into SPARQL (e.g. the
        namespace maps no ontology class the query can reach) is a successful,
        empty translation — not an HTTP 400.

        Serve used to raise ``QueryTranslationError`` here, which the MCP server
        maps to the ``INVALID_REQUEST`` semantic code, telling the caller their
        well-formed request was malformed. It must return a 200 with an empty
        ``sparqlQuery``, the same "ran, found nothing" shape ``kbSearch`` and
        ``graphTraverse`` use for an empty result.
        """
        from coa_serve.main import _handle_translate
        from coa_serve.tier2.ontop.nl_to_sparql import TranslationResult

        # A real failed-attempt trace: the handler must still surface these
        # diagnostic steps so the caller can see why the result came back empty.
        trace_steps = [{"step": "validation", "status": "error", "durationMs": 1, "detail": "no reachable class"}]
        mock_nl_to_sparql = AsyncMock()
        mock_nl_to_sparql.translate.return_value = TranslationResult(
            sparql=empty_sparql, confidence=0.0, valid=False, tbox_context=None, trace_steps=trace_steps
        )

        with patch("coa_serve.main._nl_to_sparql", mock_nl_to_sparql):
            result = await _handle_translate(
                {"query": "Show all classes in the ontology", "namespace": "test-ns"},
                "req-empty",
            )

        assert result["statusCode"] == 200
        assert result["sparqlQuery"] == ""
        assert result["confidence"]["score"] == 0.0
        assert result["trace"], "diagnostic trace must survive an empty translation"
        mock_nl_to_sparql.translate.assert_called_once_with("Show all classes in the ontology", "test-ns")


class TestHandleKbSearch:
    """Test defensive query validation on the isolated KB search handler."""

    async def test_handle_kb_search_omits_blank_optional_source_document_name(self):
        from coa_serve.main import _handle_kb_search
        from coa_serve.tier3.vector_retriever import ChunkResult

        vector_retriever = AsyncMock()
        vector_retriever.search.return_value = [
            ChunkResult(
                chunk_id="chunk-1",
                text="Evidence",
                source_doc="aws:tenant:source:document-17",
                source_doc_name="",
                relevance_score=0.8,
            )
        ]
        bedrock_client = AsyncMock()
        bedrock_client.embed.return_value = [0.1, 0.2]
        bedrock_client._embed_model_id = "embed-model"
        mock_orchestrator = MagicMock()
        mock_orchestrator._knowledge_retriever._vector = vector_retriever
        mock_orchestrator._bedrock_client = bedrock_client

        with patch("coa_serve.main._orchestrator", mock_orchestrator):
            result = await _handle_kb_search(
                {"query": "evidence", "namespace": "test-ns"},
                "req-provenance",
            )

        assert result["chunks"][0]["sourceDocumentId"] == "aws:tenant:source:document-17"
        assert "sourceDocumentName" not in result["chunks"][0]
        # The deprecated `sourceDoc` / `label` aliases are Tier-3-only: KBSearch never sent them.
        assert "sourceDoc" not in result["chunks"][0]
        assert "label" not in result["chunks"][0]

    async def test_handle_kb_search_reports_dropped_provenance_less_chunks_as_degraded(self):
        from coa_serve.main import _handle_kb_search
        from coa_serve.tier3.vector_retriever import ChunkResult, ChunkSearchResults

        vector_retriever = AsyncMock()
        vector_retriever.search.return_value = ChunkSearchResults(
            [
                ChunkResult(
                    chunk_id="chunk-1",
                    text="Evidence",
                    source_doc="aws:tenant:source:document-17",
                    relevance_score=0.8,
                ),
                ChunkResult(chunk_id="chunk-2", text="Orphan", source_doc="", relevance_score=0.7),
            ],
            dropped_anonymous_chunks=2,
        )
        bedrock_client = AsyncMock()
        bedrock_client.embed.return_value = [0.1, 0.2]
        bedrock_client._embed_model_id = "embed-model"
        mock_orchestrator = MagicMock()
        mock_orchestrator._knowledge_retriever._vector = vector_retriever
        mock_orchestrator._bedrock_client = bedrock_client

        with patch("coa_serve.main._orchestrator", mock_orchestrator):
            result = await _handle_kb_search(
                {"query": "evidence", "namespace": "test-ns"},
                "req-dropped",
            )

        assert [chunk["chunkId"] for chunk in result["chunks"]] == ["chunk-1"]
        search_steps = [step for step in result["trace"] if step["step"] == "t3.vector_search"]
        assert len(search_steps) == 1
        assert search_steps[0]["status"] == "degraded"
        assert search_steps[0]["detail"] == "1 chunks; dropped 3 anonymous or malformed document chunks"

    @pytest.mark.parametrize("query", [42, "x" * 4001])
    async def test_handle_kb_search_rejects_invalid_query_before_embedding(self, query):
        from coa_serve.main import _handle_kb_search

        mock_orchestrator = MagicMock()
        mock_orchestrator._bedrock_client = AsyncMock()
        with patch("coa_serve.main._orchestrator", mock_orchestrator):
            result = await _handle_kb_search({"query": query, "namespace": "test-ns"}, "req-invalid")

        assert result["statusCode"] == 400
        mock_orchestrator._bedrock_client.embed.assert_not_called()


class TestHandleKbSearchOptions:
    """KBSearch members: topK honoured up to the contract bound, minScore applied,
    unsupported filters rejected rather than silently ignored."""

    @staticmethod
    def _orchestrator(chunks):
        from coa_serve.tier3.vector_retriever import ChunkResult

        orch = MagicMock()
        orch._bedrock_client = AsyncMock()
        orch._bedrock_client.embed.return_value = [0.1]
        orch._bedrock_client._embed_model_id = "embed-model"
        orch._knowledge_retriever._vector.search = AsyncMock(
            return_value=[ChunkResult(chunk_id=c, text=c, source_doc="d", relevance_score=s) for c, s in chunks]
        )
        return orch

    async def _run(self, options, chunks=(("a", 0.9), ("b", 0.5), ("c", 0.2))):
        from coa_serve.main import _handle_kb_search

        orch = self._orchestrator(chunks)
        with patch("coa_serve.main._orchestrator", orch):
            result = await _handle_kb_search({"query": "q", "namespace": "ns", "options": options}, "req")
        return result, orch

    async def test_kb_search_min_score_drops_lower_scoring_chunks(self):
        result, _ = await self._run({"topK": 10, "minScore": 0.5})
        assert result["statusCode"] == 200
        assert [c["chunkId"] for c in result["chunks"]] == ["a", "b"]

    async def test_kb_search_without_min_score_returns_every_chunk(self):
        result, _ = await self._run({"topK": 10})
        assert [c["chunkId"] for c in result["chunks"]] == ["a", "b", "c"]

    async def test_kb_search_top_k_up_to_contract_bound_reaches_retriever(self):
        """topK=100 is valid on the contract; it must not be cut to the Tier-3 default cap."""
        from coa_serve.main import KB_SEARCH_MAX_TOP_K

        _, orch = await self._run({"topK": 100})
        kwargs = orch._knowledge_retriever._vector.search.call_args.kwargs
        assert kwargs["top_k"] == 100
        assert kwargs["max_top_k"] == KB_SEARCH_MAX_TOP_K == 100

    @pytest.mark.parametrize(
        "options",
        [
            {"topK": 0},
            {"topK": 101},
            {"topK": "10"},
            {"topK": True},
            {"minScore": "0.5"},
            {"minScore": float("nan")},
            {"minScore": -0.1},
            {"sourceFilter": ["doc-1"]},
            {"entityFilter": ["Acme"]},
            "not-an-object",
        ],
    )
    async def test_kb_search_rejects_invalid_or_unsupported_options(self, options):
        result, orch = await self._run(options)
        assert result["statusCode"] == 400
        orch._bedrock_client.embed.assert_not_called()

    def test_kb_search_top_k_bound_matches_smithy_model(self):
        """``KB_SEARCH_{MIN,MAX}_TOP_K`` are the model's ``KBSearch.topK`` @range."""
        from coa_serve.main import KB_SEARCH_MAX_TOP_K, KB_SEARCH_MIN_TOP_K

        assert _smithy_member_range("KBSearch", "topK") == (KB_SEARCH_MIN_TOP_K, KB_SEARCH_MAX_TOP_K)

    async def test_kb_search_default_top_k_is_within_bounds_and_applied(self):
        from coa_serve.main import KB_SEARCH_DEFAULT_TOP_K, KB_SEARCH_MAX_TOP_K, KB_SEARCH_MIN_TOP_K

        assert KB_SEARCH_MIN_TOP_K <= KB_SEARCH_DEFAULT_TOP_K <= KB_SEARCH_MAX_TOP_K
        _, orch = await self._run({})
        assert orch._knowledge_retriever._vector.search.call_args.kwargs["top_k"] == KB_SEARCH_DEFAULT_TOP_K

    async def test_kb_search_accepts_min_top_k(self):
        from coa_serve.main import KB_SEARCH_MIN_TOP_K

        result, orch = await self._run({"topK": KB_SEARCH_MIN_TOP_K})
        assert result["statusCode"] == 200
        assert orch._knowledge_retriever._vector.search.call_args.kwargs["top_k"] == KB_SEARCH_MIN_TOP_K

    async def test_kb_search_empty_filters_are_accepted(self):
        """An empty filter list restricts nothing, so it is not a request to filter."""
        result, _ = await self._run({"sourceFilter": [], "entityFilter": []})
        assert result["statusCode"] == 200


class TestNamespaceAdmissionGate:
    """CWE-862: invoke() gates every namespace-scoped surface before dispatch.

    Runs the REAL admission gate (restoring it over the module-level bypass) so a
    denied namespace short-circuits to 403 BEFORE any retrieval or orchestration,
    for both an isolated action (kbSearch) and the full query path.
    """

    @pytest.fixture(autouse=True)
    def _reset_and_restore_gate(self):
        import coa_serve.main as main_mod

        main_mod._config = None
        main_mod._orchestrator = None
        main_mod._sources_registry = None
        # Restore the real gate over the module-level bypass fixture.
        with patch("coa_serve.main._authorize_namespace_access", _REAL_ADMISSION_GATE):
            yield
        main_mod._config = None
        main_mod._orchestrator = None
        main_mod._sources_registry = None

    @staticmethod
    def _orchestrator(*, denied: bool):
        from coa_serve.tier2.sql_firewall import FirewallResult

        orch = MagicMock()
        orch.authorize_namespace.return_value = FirewallResult(
            denied=denied, authorized_sql="", reason="not permitted" if denied else None
        )
        orch.resolve = AsyncMock(
            return_value=InvokeResponse(
                result=QueryResult(
                    tier=3,
                    confidence=ConfidenceScore(score=0.5, rationale="ok"),
                    trace=[TraceStep(step="s", status="success", duration_ms=0)],
                    metadata={},
                ),
            )
        )
        # Isolated-action dependencies — must never be touched on a denied request.
        orch._knowledge_retriever = MagicMock()
        orch._knowledge_retriever._vector = AsyncMock()
        orch._bedrock_client = AsyncMock()
        return orch

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_kb_search_denied_returns_403_without_retrieval(self, mock_resolve, mock_init):
        import coa_serve.main as main_mod
        from coa_serve.role_resolver import ResolvedProfile

        mock_init.return_value = None
        mock_resolve.return_value = ResolvedProfile(user_id="attacker")
        orch = self._orchestrator(denied=True)
        main_mod._orchestrator = orch

        result = await _invoke_collect({"action": "kbSearch", "query": "secret", "namespace": "victim"})

        assert result["statusCode"] == 403
        assert result["error"] == "AccessDeniedError"
        orch.authorize_namespace.assert_called_once()
        orch._bedrock_client.embed.assert_not_called()
        orch._knowledge_retriever._vector.search.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_streaming_denial_is_a_typed_error_event(self, mock_resolve, mock_init):
        # A streaming caller (the web Playground) only renders envelopes whose
        # `type` is one of step/token/done/error/rows, so the admission denial
        # must arrive as a typed error event rather than a flat dict.
        import coa_serve.main as main_mod
        from coa_serve.role_resolver import ResolvedProfile

        mock_init.return_value = None
        mock_resolve.return_value = ResolvedProfile(user_id="attacker")
        orch = self._orchestrator(denied=True)
        main_mod._orchestrator = orch

        result = await _invoke_collect({"query": "secret", "namespace": "victim", "stream": True})

        assert result["type"] == "error"
        # The client type guard also requires a string requestId.
        assert isinstance(result["requestId"], str)
        # Exact payload: the generic message, never the Cedar reason.
        assert result["payload"] == {"error": "AccessDenied", "message": "Access denied", "statusCode": 403}
        assert "not permitted" not in str(result)
        orch.authorize_namespace.assert_called_once()
        orch.resolve.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_streaming_grant_lookup_failure_is_a_typed_503_event(self, mock_resolve, mock_init):
        """The other arm of the name mapping: a non-deny admission error keeps its own
        name and status, still as a typed event, and still before any orchestration."""
        import coa_serve.main as main_mod

        mock_init.return_value = None
        mock_resolve.side_effect = RuntimeError("dynamodb throttled")
        orch = self._orchestrator(denied=False)
        main_mod._orchestrator = orch

        result = await _invoke_collect({"query": "hello", "namespace": "mine", "stream": True})

        assert result["type"] == "error"
        assert result["payload"]["statusCode"] == 503
        assert result["payload"]["error"] == "GrantUnreadableError"
        assert "dynamodb" not in str(result).lower()
        orch.resolve.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_blocking_denial_keeps_the_flat_error_shape(self, mock_resolve, mock_init):
        # MCP and the data-layer actions read the flat shape; it must not change.
        import coa_serve.main as main_mod
        from coa_serve.role_resolver import ResolvedProfile

        mock_init.return_value = None
        mock_resolve.return_value = ResolvedProfile(user_id="attacker")
        main_mod._orchestrator = self._orchestrator(denied=True)

        result = await _invoke_collect({"query": "secret", "namespace": "victim"})

        assert "type" not in result
        assert result["error"] == "AccessDeniedError"
        assert result["statusCode"] == 403

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_query_denied_returns_403_without_orchestration(self, mock_resolve, mock_init):
        import coa_serve.main as main_mod
        from coa_serve.role_resolver import ResolvedProfile

        mock_init.return_value = None
        mock_resolve.return_value = ResolvedProfile(user_id="attacker")
        orch = self._orchestrator(denied=True)
        main_mod._orchestrator = orch

        result = await _invoke_collect({"query": "secret", "namespace": "victim", "options": {"tierOverride": 3}})

        assert result["statusCode"] == 403
        orch.resolve.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_translate_denied_returns_403_without_translation(self, mock_resolve, mock_init):
        """`translate`, an isolated action, must pass the namespace admission gate."""
        import coa_serve.main as main_mod
        from coa_serve.role_resolver import ResolvedProfile

        mock_init.return_value = None
        mock_resolve.return_value = ResolvedProfile(user_id="attacker")
        orch = self._orchestrator(denied=True)
        main_mod._orchestrator = orch
        nl = AsyncMock()

        with patch("coa_serve.main._nl_to_sparql", nl):
            result = await _invoke_collect({"action": "translate", "query": "secret", "namespace": "victim"})

        assert result["statusCode"] == 403
        assert result["error"] == "AccessDeniedError"
        orch.authorize_namespace.assert_called_once()
        nl.translate.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_graph_traverse_denied_returns_403_without_traversal(self, mock_resolve, mock_init):
        """`graphTraverse`, an isolated action, must pass the namespace admission gate."""
        import coa_serve.main as main_mod
        from coa_serve.role_resolver import ResolvedProfile

        mock_init.return_value = None
        mock_resolve.return_value = ResolvedProfile(user_id="attacker")
        orch = self._orchestrator(denied=True)
        graph = AsyncMock()
        orch._knowledge_retriever._graph = graph
        main_mod._orchestrator = orch

        result = await _invoke_collect(
            {
                "action": "graphTraverse",
                "namespace": "victim",
                "options": {"startUri": "https://example.com/ontology#Claim"},
            }
        )

        assert result["statusCode"] == 403
        assert result["error"] == "AccessDeniedError"
        orch.authorize_namespace.assert_called_once()
        graph.traverse_graph.assert_not_called()

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_grant_lookup_failure_fails_closed_as_retryable(self, mock_resolve, mock_init):
        """A DynamoDB fault rejects the request with a retryable 503 before any authorization decision."""
        import coa_serve.main as main_mod

        mock_init.return_value = None
        mock_resolve.side_effect = RuntimeError("dynamodb throttled")
        orch = self._orchestrator(denied=False)
        main_mod._orchestrator = orch

        result = await _invoke_collect({"query": "hello", "namespace": "mine"})

        assert result["statusCode"] == 503
        # Rejected before any authorization decision or orchestration.
        orch.authorize_namespace.assert_not_called()
        orch.resolve.assert_not_called()
        # The internal cause must not reach the caller.
        assert "dynamodb" not in str(result).lower()

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    async def test_allowed_namespace_reaches_orchestrator(self, mock_resolve, mock_init):
        import coa_serve.main as main_mod
        from coa_serve.role_resolver import ResolvedProfile

        mock_init.return_value = None
        mock_resolve.return_value = ResolvedProfile(user_id="owner")
        orch = self._orchestrator(denied=False)
        main_mod._orchestrator = orch

        result = await _invoke_collect({"query": "hello", "namespace": "mine"})

        orch.authorize_namespace.assert_called_once()
        orch.resolve.assert_awaited_once()
        assert result.get("statusCode", 200) != 403


class TestResolvePrincipal:
    """resolve_principal centralizes the JWT-authoritative (user_id, groups) rule."""

    def test_jwt_sub_and_groups_win_over_body(self):
        from coa_serve.identity import resolve_principal

        uid, groups = resolve_principal(
            {"userId": "body-attacker", "groups": ["admin"]},
            "jwt-sub",
            "a@x.com",
            ["viewer"],
        )
        assert uid == "jwt-sub"
        assert groups == ["viewer"]

    def test_authenticated_caller_with_no_groups_does_not_fall_back_to_body(self):
        """A JWT with no groups is authenticated-with-no-groups, not "use the body"."""
        from coa_serve.identity import resolve_principal

        uid, groups = resolve_principal({"groups": ["admin"]}, "jwt-sub", "", [])
        assert uid == "jwt-sub"
        assert groups == []

    def test_profile_fallback_only_without_jwt_under_the_local_switch(self):
        """ALLOW_BODY_IDENTITY is on in unit tests; test_body_identity.py covers it off."""
        from coa_serve.identity import resolve_principal

        uid, groups = resolve_principal({"userId": "u1", "groups": ["g1"]}, "", "", [])
        assert uid == "u1"
        assert groups == ["g1"]

    def test_comma_joined_group_string_is_normalized(self):
        from coa_serve.identity import resolve_principal

        _, groups = resolve_principal({"groups": "g1, g2 ,, g3"}, "", "", [])
        assert groups == ["g1", "g2", "g3"]

    @pytest.mark.parametrize("bad", [42, {"a": 1}, 3.5, True])
    def test_malformed_groups_type_is_discarded(self, bad):
        """`profile` is attacker-controlled on the direct path — a non-list/str
        `groups` must not escape and violate the list[str] contract.
        """
        from coa_serve.identity import resolve_principal

        _, groups = resolve_principal({"groups": bad}, "", "", [])
        assert groups == []

    def test_non_string_group_members_are_dropped(self):
        from coa_serve.identity import resolve_principal

        _, groups = resolve_principal({"groups": ["ok", 7, None, "  ", "also-ok"]}, "", "", [])
        assert groups == ["ok", "also-ok"]


class TestTier2QualifierWiring:
    """Both Tier-2 strategies must be handed the sources registry.

    ``sources_registry`` is an OPTIONAL constructor argument on both strategies (it
    has to be — the unit suites construct them without one), and its absence is
    silent: ``qualify_cross_source_sql`` cannot resolve a catalog and leaves the SQL
    bare. Asserted statically because ``_ensure_initialized`` needs live AWS clients.
    """

    @staticmethod
    def _kwargs_per_call(class_name: str) -> list[set[str]]:
        import coa_serve.main as main_mod

        tree = ast.parse(inspect.getsource(main_mod))
        return [
            {kw.arg for kw in node.keywords if kw.arg}
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == class_name
        ]

    @pytest.mark.parametrize("strategy_class", ["VKGTranslator", "NLtoSQLStrategy"])
    def test_every_construction_passes_the_sources_registry(self, strategy_class):
        calls = self._kwargs_per_call(strategy_class)
        assert calls, (
            f"{strategy_class} is no longer constructed in coa_serve.main — if it moved, move this "
            f"wiring assertion with it rather than deleting it."
        )
        for kwargs in calls:
            assert "sources_registry" in kwargs, (
                f"{strategy_class}(...) in coa_serve.main omits sources_registry, so cross-source SQL "
                f"silently stays unqualified in production "
                f"(table_qualifier needs the "
                f"registry to resolve each table's Athena catalog). Got kwargs={sorted(kwargs)}."
            )


class TestServedVersionWiring:
    """Every reader of the ontology version Neptune serves gets the one reader ``main`` builds.

    ``served_versions`` is optional wherever it is taken, and its absence is silent:
    without it the VKG skew guard compares nothing (stale-mapping Ontop answers after a
    deploy come back), and the deep-reasoning ontology lookup falls back to a cache of
    its own, which switches to a new version at another moment. Asserted statically,
    like the sources-registry wiring above.
    """

    @pytest.mark.parametrize("callee", ["VKGTranslator", "build_agentic_retriever"])
    def test_every_consumer_is_given_the_reader(self, callee):
        calls = TestTier2QualifierWiring._kwargs_per_call(callee)
        assert calls, f"{callee} is no longer called in coa_serve.main; move this wiring assertion with it."
        for kwargs in calls:
            assert "served_versions" in kwargs, (
                f"{callee}(...) in coa_serve.main omits served_versions. Got kwargs={sorted(kwargs)}."
            )

    def test_one_reader_is_built(self):
        assert len(TestTier2QualifierWiring._kwargs_per_call("ServedVersionReader")) == 1


class TestEvidenceScreenerWiring:
    """The deep-reasoning retriever screens its SQL writer's document evidence like Standard mode's chunks.

    ``chunk_screener`` is optional on ``build_agentic_retriever`` and its absence is
    silent: the evidence (``sqlWithEvidence``) reaches the writer unscreened. The
    retriever is built on the query path (``build_query_path``), so the wiring is
    asserted statically, like the sources-registry wiring above.
    """

    def test_the_deep_reasoning_retriever_is_given_the_screener(self):
        calls = TestTier2QualifierWiring._kwargs_per_call("build_agentic_retriever")
        assert calls, "build_agentic_retriever is no longer called in coa_serve.main; move this assertion with it."
        for kwargs in calls:
            assert "chunk_screener" in kwargs, f"build_agentic_retriever(...) omits chunk_screener: {sorted(kwargs)}"


class TestUnmappedTermsWiring:
    """Both Tier 2 writers get the one reader of the terms no table maps that ``main`` builds.

    ``unmapped_terms`` is optional on both and its absence is silent: that writer is
    told nothing and answers a question about such a term with a stand-in, as before.
    Asserted statically, like the sources-registry wiring above.
    """

    @pytest.mark.parametrize("callee", ["NLtoSPARQL", "SQLGenerator"])
    def test_both_writers_are_given_the_reader(self, callee):
        calls = TestTier2QualifierWiring._kwargs_per_call(callee)
        assert calls, f"{callee} is no longer called in coa_serve.main; move this wiring assertion with it."
        for kwargs in calls:
            assert "unmapped_terms" in kwargs, f"{callee}(...) in coa_serve.main omits unmapped_terms: {sorted(kwargs)}"

    def test_one_reader_is_built(self):
        assert len(TestTier2QualifierWiring._kwargs_per_call("UnmappedTermsReader")) == 1


class TestHandleGraphTraverseOptions:
    """GraphTraverse members are validated against the contract (the MCP server calls
    this action directly, so the REST edge is not the only way in)."""

    _URI = "https://example.com/ontology#Claim"

    async def _run(self, options, entities=None):
        from coa_serve.main import _handle_graph_traverse

        orch = MagicMock()
        orch._knowledge_retriever._graph.traverse_graph = AsyncMock(return_value=entities or [])
        with patch("coa_serve.main._orchestrator", orch):
            result = await _handle_graph_traverse({"namespace": "ns", "options": options}, "req")
        return result, orch._knowledge_retriever._graph.traverse_graph

    async def test_defaults_apply_when_members_are_absent(self):
        result, traverse = await self._run({"startUri": self._URI})
        assert result["statusCode"] == 200
        assert traverse.call_args.kwargs["max_hops"] == 2

    async def test_max_results_is_forwarded_to_the_traverser(self):
        result, traverse = await self._run({"startUri": self._URI, "maxResults": 3})
        assert result["statusCode"] == 200
        assert traverse.call_args.kwargs["max_results"] == 3

    async def test_boundary_values_are_accepted(self):
        options = {
            "startUri": "urn:coa:customer:acme-corp",
            "maxDepth": 5,
            "maxResults": 1000,
            "direction": "incoming",
            "relationshipFilter": ["urn:coa:rel:placed"],
        }
        result, traverse = await self._run(options)
        assert result["statusCode"] == 200
        assert traverse.call_args.kwargs["max_hops"] == 5

    @pytest.mark.parametrize(
        "options",
        [
            {},
            {"startUri": ""},
            {"startUri": 42},
            {"startUri": "not-an-iri"},
            {"startUri": "https://example.com/a b"},
            {"startUri": "https://example.com/a>"},
            {"startUri": "https://example.com/a\n"},
            {"startUri": "https://example.com/" + "a" * 2048},
            {"startUri": _URI, "maxDepth": 0},
            {"startUri": _URI, "maxDepth": -1},
            {"startUri": _URI, "maxDepth": 6},
            {"startUri": _URI, "maxDepth": "2"},
            {"startUri": _URI, "maxDepth": 2.0},
            {"startUri": _URI, "maxDepth": True},
            {"startUri": _URI, "maxResults": 0},
            {"startUri": _URI, "maxResults": 1001},
            {"startUri": _URI, "direction": "sideways"},
            {"startUri": _URI, "direction": ["both"]},
            {"startUri": _URI, "relationshipFilter": "urn:p"},
            {"startUri": _URI, "relationshipFilter": [""]},
            {"startUri": _URI, "relationshipFilter": ["urn:p"] * 51},
            "not-an-object",
        ],
    )
    async def test_out_of_contract_options_are_rejected_before_traversal(self, options):
        result, traverse = await self._run(options)
        assert result["statusCode"] == 400
        traverse.assert_not_called()

    def test_bounds_match_smithy_model(self):
        from coa_serve import main

        assert _smithy_member_range("GraphTraverse", "maxDepth") == (
            main.GRAPH_TRAVERSE_MIN_DEPTH,
            main.GRAPH_TRAVERSE_MAX_DEPTH,
        )
        assert _smithy_member_range("GraphTraverse", "maxResults") == (
            main.GRAPH_TRAVERSE_MIN_RESULTS,
            main.GRAPH_TRAVERSE_MAX_RESULTS,
        )
        assert main.GRAPH_TRAVERSE_MIN_DEPTH <= main.GRAPH_TRAVERSE_DEFAULT_DEPTH <= main.GRAPH_TRAVERSE_MAX_DEPTH
        assert main.GRAPH_TRAVERSE_MIN_RESULTS <= main.GRAPH_TRAVERSE_DEFAULT_RESULTS <= main.GRAPH_TRAVERSE_MAX_RESULTS

    def test_direction_and_filter_bounds_match_smithy_model(self):
        from coa_serve import main

        text = _SERVE_SMITHY.read_text()
        enum = re.search(r"enum TraversalDirection \{(.*?)\n\}", text, re.S)
        assert enum, "TraversalDirection enum not found in serve.smithy"
        assert set(re.findall(r'=\s*"([^"]+)"', enum.group(1))) == main.GRAPH_TRAVERSE_DIRECTIONS
        list_max = re.search(r"@length\(max: (\d+)\)\nlist FilterValueList", text)
        value_max = re.search(r"@length\(min: 1, max: (\d+)\)\nstring FilterValue\b", text)
        assert list_max and value_max, "FilterValueList / FilterValue bounds not found in serve.smithy"
        assert int(list_max.group(1)) == main._FILTER_VALUE_LIST_MAX_ITEMS
        assert int(value_max.group(1)) == main._FILTER_VALUE_MAX_LENGTH

    def test_start_uri_constraint_matches_smithy_model(self):
        """The traverser's IRI gate is the model's ``TraversalStartUri`` constraint."""
        from coa_serve.tier3 import graph_traverser

        text = _SERVE_SMITHY.read_text()
        shape = re.search(r'@length\(min: 1, max: (\d+)\)\n@pattern\("(.*)"\)\nstring TraversalStartUri', text)
        assert shape, "TraversalStartUri shape not found in serve.smithy"
        assert int(shape.group(1)) == graph_traverser.MAX_TRAVERSAL_URI_LENGTH
        smithy_pattern = shape.group(2).encode().decode("unicode_escape")
        probes = [
            "https://example.com/ontology#Claim",
            "http://x",
            "urn:coa:customer:acme-corp",
            "urn:-bad",
            "ftp://example.com/x",
            "https://example.com/a b",
            'https://example.com/a"',
            "https://example.com/a;b",
            "https://example.com/a\\b",
            "https://example.com/a`",
            "",
        ]
        for probe in probes:
            assert bool(re.fullmatch(smithy_pattern, probe)) == graph_traverser.is_traversable_uri(probe), probe


class TestIncludeDebugInfoGate:
    """``main`` forwards ``includeDebugInfo`` to the orchestrator unchanged for every role;
    the orchestrator does the per-artifact authorization."""

    @staticmethod
    def _resolved(global_roles=(), resource_roles=()):
        from coa_serve.role_resolver import ResolvedProfile

        return ResolvedProfile(user_id="u", global_roles=list(global_roles), resource_roles=list(resource_roles))

    @patch("coa_serve.main._ensure_initialized")
    @patch("coa_serve.main.resolve_profile")
    @pytest.mark.parametrize(
        ("global_roles", "resource_roles"),
        [
            (["platform-admin"], []),
            ([], [{"role": "namespace-owner", "resourceUID": "demo"}]),
            ([], [{"role": "data-steward", "resourceUID": "demo"}]),
            ([], [{"role": "data-analyst", "resourceUID": "demo"}]),
            (["global-viewer"], []),
            ([], []),
        ],
    )
    async def test_flag_is_forwarded_unchanged_for_every_role(
        self, mock_resolve, mock_init, global_roles, resource_roles, config
    ):
        import coa_serve.main as main_mod

        mock_init.return_value = None
        mock_resolve.return_value = self._resolved(global_roles, resource_roles)
        orch = MagicMock()
        orch.resolve = AsyncMock(
            return_value=InvokeResponse(
                result=QueryResult(
                    tier=2,
                    confidence=ConfidenceScore(score=0.9, rationale="ok"),
                    trace=[TraceStep(step="s", status="success", duration_ms=0)],
                    metadata={},
                )
            )
        )
        with patch.object(main_mod, "_orchestrator", orch):
            await _invoke_collect(
                {
                    "query": "q",
                    "namespace": "demo",
                    "profile": {"userId": "u"},
                    "options": {"includeDebugInfo": True},
                }
            )

        assert orch.resolve.call_args[0][0].options["includeDebugInfo"] is True


# Sentinel scan: each test plants distinctive schema names in every field that
# can carry them and asserts NONE survives anywhere in the serialized output —
# so a leak through a field nobody listed still fails the test.
_SB_TABLE = "sb_sentinel_orders"
_SB_CLASS = "http://example.com/sb#SentinelOrder"
_SB_PROP = "http://example.com/sb#hasSentinelLine"
_SB_SENTINELS = (_SB_TABLE, _SB_CLASS, _SB_PROP)


def _sb_vis(source: bool, ontology: bool):
    return SchemaVisibility(source=source, ontology=ontology)


def _sb_leaks(obj) -> list[str]:
    import json

    blob = json.dumps(obj, default=str)
    return [s for s in _SB_SENTINELS if s in blob]


_SB_SQL = f"SELECT sum(amount) FROM {_SB_TABLE}"
_SB_SPARQL = f"SELECT ?x WHERE {{ ?x a <{_SB_CLASS}> }}"


def _sb_query_result(artifacts: bool = False) -> QueryResult:
    """What the orchestrator returns: the gated SQL/SPARQL only with ``artifacts``
    (opt-in AND the right), the ungated pair always kept privately for the scrub."""
    return QueryResult(
        tier=3,
        confidence=ConfidenceScore(score=0.8, rationale="ok"),
        result_rows=[{"total": 42}],
        synthesized_answer="The total is 42.",
        query_used=_SB_SQL if artifacts else None,
        sparql_generated=_SB_SPARQL if artifacts else None,
        graph_context={"entities": [{"uri": "urn:i:1", "type": _SB_CLASS, "relationships": [_SB_PROP]}]},
        trace=[
            TraceStep(step="t2.sql.generate", status="success", duration_ms=5, detail={"tables": [_SB_TABLE]}),
            TraceStep(step="t3.ontology_edge_filter", status="success", duration_ms=1, detail=f"kept {_SB_PROP}"),
        ],
        metadata={"retrieved_tables": [_SB_TABLE], "expanded_tables": [_SB_TABLE], "columns": ["total"]},
    ).with_raw_artifacts(query_used=_SB_SQL, sparql=_SB_SPARQL)


class TestSchemaBlindEntrypointScrub:
    """Every serve exit withholds schema from a caller lacking viewSource/viewOntology."""

    def _orch(self, vis, result: QueryResult | None = None):
        import coa_serve.main as main_mod

        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=vis)
        artifacts = isinstance(vis, SchemaVisibility) and vis.source
        orch.resolve = AsyncMock(return_value=InvokeResponse(result=result or _sb_query_result(artifacts)))
        main_mod._orchestrator = orch
        main_mod._session_manager = None
        main_mod._session_metadata = None
        return orch

    @patch("coa_serve.main._ensure_initialized")
    async def test_blocking_query_schema_blind_gets_results_only(self, mock_init):
        mock_init.return_value = None
        self._orch(_sb_vis(False, False))
        out = await _invoke_collect({"query": "total?", "namespace": "demo", "options": {"includeDebugInfo": True}})
        result = out["result"]
        assert result["resultRows"] == [{"total": 42}]
        assert result["synthesizedAnswer"] == "The total is 42."
        assert [s["step"] for s in result["trace"]] == ["t2.sql.generate", "t3.ontology_edge_filter"]
        assert all("detail" not in s for s in result["trace"])
        assert result["metadata"]["columns"] == ["total"]  # result shape kept
        assert _sb_leaks(out) == []

    @patch("coa_serve.main._ensure_initialized")
    async def test_blocking_query_full_visibility_is_unchanged(self, mock_init):
        mock_init.return_value = None
        self._orch(_sb_vis(True, True))
        out = await _invoke_collect({"query": "total?", "namespace": "demo"})
        result = out["result"]
        assert _SB_TABLE in result["queryUsed"]
        assert result["graphContext"]["entities"][0]["type"] == _SB_CLASS
        assert result["metadata"]["retrieved_tables"] == [_SB_TABLE]
        assert result["trace"][0]["detail"] == {"tables": [_SB_TABLE]}

    @patch("coa_serve.main._ensure_initialized")
    async def test_blocking_query_source_only_keeps_sql_withholds_ontology(self, mock_init):
        mock_init.return_value = None
        self._orch(_sb_vis(True, False))
        result = (await _invoke_collect({"query": "total?", "namespace": "demo"}))["result"]
        assert _SB_TABLE in result["queryUsed"]
        assert result["metadata"]["retrieved_tables"] == [_SB_TABLE]
        assert "sparqlGenerated" not in result
        assert result["graphContext"] == {"entities": []}
        assert all("detail" not in s for s in result["trace"])  # trace details need BOTH rights

    @patch("coa_serve.main._ensure_initialized")
    async def test_unresolved_visibility_fails_closed(self, mock_init):
        """A stand-in (non-SchemaVisibility) decision must never read as 'may see all'."""
        mock_init.return_value = None
        self._orch(MagicMock())  # truthy .full — must still withhold
        out = await _invoke_collect({"query": "total?", "namespace": "demo"})
        assert _sb_leaks(out) == []

    @patch("coa_serve.main._ensure_initialized")
    @pytest.mark.parametrize("full", [False, True])
    async def test_streaming_query_scrubs_steps_and_done(self, mock_init, full):
        import json

        mock_init.return_value = None
        orch = self._orch(_sb_vis(full, full))

        async def resolve(
            request, trace=None, on_token=None, conversation_history=None, deadline=None, authorization=None
        ):
            if trace:
                trace.record(step="t2.sql.generate", status="success", duration_ms=5, detail={"tables": [_SB_TABLE]})
            return InvokeResponse(result=_sb_query_result(full))

        orch.resolve = resolve
        events = await _invoke_collect({"query": "total?", "namespace": "demo", "stream": True})
        steps = [e for e in events if isinstance(e, dict) and e.get("type") == "step"]
        done = [e for e in events if isinstance(e, dict) and e.get("type") == "done"]
        assert steps, "expected the recorded step to be streamed"
        assert len(done) == 1 and done[0]["payload"]["result"]["resultRows"] == [{"total": 42}]
        if full:  # positive control: the same step carries the sentinel for a full-visibility caller
            assert _SB_TABLE in json.dumps(steps[0], default=str)
        else:
            assert _sb_leaks(events) == []

    @patch("coa_serve.main._ensure_initialized")
    async def test_translate_schema_blind_withholds_sparql(self, mock_init):
        mock_init.return_value = None
        self._orch(_sb_vis(False, False))
        nl = AsyncMock()
        nl.translate.return_value = MagicMock(
            sparql=f"SELECT ?x WHERE {{ ?x a <{_SB_CLASS}> }}", confidence=0.9, trace_steps=[]
        )
        with patch("coa_serve.main._nl_to_sparql", nl):
            out = await _invoke_collect({"action": "translate", "query": "orders", "namespace": "demo"})
        assert out["statusCode"] == 200
        assert out["sparqlQuery"] == ""
        assert _sb_leaks(out) == []

    @patch("coa_serve.main._ensure_initialized")
    async def test_translate_ontology_viewer_gets_sparql(self, mock_init):
        mock_init.return_value = None
        self._orch(_sb_vis(True, True))
        nl = AsyncMock()
        nl.translate.return_value = MagicMock(
            sparql=f"SELECT ?x WHERE {{ ?x a <{_SB_CLASS}> }}", confidence=0.9, trace_steps=[]
        )
        with patch("coa_serve.main._nl_to_sparql", nl):
            out = await _invoke_collect({"action": "translate", "query": "orders", "namespace": "demo"})
        assert _SB_CLASS in out["sparqlQuery"]

    @patch("coa_serve.main._ensure_initialized")
    @pytest.mark.parametrize(("vis", "expect_entities"), [((False, False), False), ((True, True), True)])
    async def test_graph_traverse_entities_gated_on_view_ontology(self, mock_init, vis, expect_entities):
        mock_init.return_value = None
        orch = self._orch(_sb_vis(*vis))
        entity = MagicMock(uri="urn:i:1", label="Order 1", type=_SB_CLASS)
        entity.relationships = [
            {"source_uri": "urn:i:1", "predicate_uri": _SB_PROP, "target_uri": "urn:i:2", "predicate_label": "Line"}
        ]
        orch._knowledge_retriever._graph.traverse_graph = AsyncMock(return_value=[entity])
        out = await _invoke_collect(
            {"action": "graphTraverse", "namespace": "demo", "options": {"startUri": "urn:i:1"}}
        )
        assert out["statusCode"] == 200
        if expect_entities:
            assert out["entities"][0]["type"] == _SB_CLASS
            assert out["relationships"][0]["predicateUri"] == _SB_PROP
        else:
            assert out["entities"] == [] and out["relationships"] == []
            assert _sb_leaks(out) == []


class TestDenyMessageDoesNotNameSchema:
    """A firewall deny reason names tables/columns; it must stay server-side."""

    @patch("coa_serve.main._ensure_initialized")
    @pytest.mark.parametrize("stream", [False, True])
    async def test_access_denied_reason_never_reaches_client(self, mock_init, stream):
        import coa_serve.main as main_mod
        from coa_serve.exceptions import AccessDeniedError

        mock_init.return_value = None
        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=_sb_vis(False, False))
        orch.resolve = AsyncMock(
            side_effect=AccessDeniedError(f"Access denied to column(s): {_SB_TABLE}.sb_col_secret")
        )
        main_mod._orchestrator = orch
        main_mod._session_manager = None
        main_mod._session_metadata = None

        out = await _invoke_collect({"query": "q", "namespace": "demo", "stream": stream})
        assert _sb_leaks(out) == []
        assert "sb_col_secret" not in str(out)


class TestSchemaBlindEntrypointGuards:
    """Schema-blind entrypoint: streamed tokens, schema-naming error text, session replay."""

    def _orch(self, vis):
        import coa_serve.main as main_mod

        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=vis)
        main_mod._orchestrator = orch
        main_mod._session_manager = None
        main_mod._session_metadata = None
        return orch

    @patch("coa_serve.main._ensure_initialized")
    @pytest.mark.parametrize(("vis", "streams_tokens"), [((False, False), False), ((True, True), True)])
    async def test_answer_tokens_streamed_only_with_full_visibility(self, mock_init, vis, streams_tokens):
        mock_init.return_value = None
        orch = self._orch(_sb_vis(*vis))

        async def resolve(
            request, trace=None, on_token=None, conversation_history=None, deadline=None, authorization=None
        ):
            if on_token:
                await on_token(f"see {_SB_CLASS}")
            return InvokeResponse(result=_sb_query_result())

        orch.resolve = resolve
        events = await _invoke_collect({"query": "q", "namespace": "demo", "stream": True})
        tokens = [e for e in events if isinstance(e, dict) and e.get("type") == "token"]
        assert bool(tokens) is streams_tokens
        if not streams_tokens:
            assert _sb_leaks(events) == []

    @patch("coa_serve.main._ensure_initialized")
    @pytest.mark.parametrize("stream", [False, True])
    async def test_ambiguous_reference_message_withheld_without_view_source(self, mock_init, stream):
        from coa_serve.exceptions import AmbiguousReferenceError

        mock_init.return_value = None
        orch = self._orch(_sb_vis(False, False))
        orch.resolve = AsyncMock(
            side_effect=AmbiguousReferenceError(f"table {_SB_TABLE!r} exists in more than one data source or schema")
        )
        out = await _invoke_collect({"query": "q", "namespace": "demo", "stream": stream})
        assert _SB_TABLE not in str(out)
        assert "more than one source" in str(out)

    @patch("coa_serve.main._ensure_initialized")
    async def test_ambiguous_reference_message_kept_for_source_viewer(self, mock_init):
        from coa_serve.exceptions import AmbiguousReferenceError

        mock_init.return_value = None
        orch = self._orch(_sb_vis(True, True))
        orch.resolve = AsyncMock(side_effect=AmbiguousReferenceError(f"table {_SB_TABLE!r} is ambiguous"))
        out = await _invoke_collect({"query": "q", "namespace": "demo"})
        assert _SB_TABLE in out["message"]

    @patch("coa_serve.main._ensure_initialized")
    async def test_session_history_replay_is_rescrubbed(self, mock_init):
        import coa_serve.main as main_mod

        mock_init.return_value = None
        self._orch(_sb_vis(False, False))
        main_mod._session_manager = MagicMock()
        stored = [
            {
                "role": "assistant",
                "content": f"see {_SB_CLASS}",
                "metadata": {"queryUsed": f"SELECT 1 FROM {_SB_TABLE}", "trace": [{"step": "s", "detail": _SB_TABLE}]},
            }
        ]
        history = {"sessionId": "s1", "messages": stored, "statusCode": 200}
        with (
            patch("coa_serve.main.handle_get_session_history", AsyncMock(return_value=history)),
            patch("coa_serve.main._replay_access", AsyncMock(return_value=(_sb_vis(False, False), False))) as mock_vis,
        ):
            out = await _invoke_collect({"action": "getSessionHistory", "sessionId": "s1", "namespace": "demo"})
        mock_vis.assert_awaited_once()
        assert _sb_leaks(out) == []
        assert out["messages"][0]["metadata"]["trace"] == [{"step": "s"}]

    async def test_replay_visibility_fails_closed_without_namespace_or_on_error(self):
        from coa_serve.main import _replay_visibility

        assert await _replay_visibility({}, "", "u", None, []) == _sb_vis(False, False)
        with patch("coa_serve.main.resolve_profile", side_effect=RuntimeError("ddb down")):
            assert await _replay_visibility({}, "demo", "u", None, []) == _sb_vis(False, False)


class TestBlockingSession:
    """A blocking request with ``sessionId`` (an MCP follow-up) continues that session."""

    @patch("coa_serve.main._ensure_initialized")
    async def test_blocking_request_with_session_id_loads_history_returns_and_persists_it(self, mock_init):
        import coa_serve.main as main_mod

        mock_init.return_value = None
        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=FULL_VISIBILITY)
        orch.resolve = AsyncMock(return_value=InvokeResponse(result=_sb_query_result()))
        main_mod._orchestrator = orch
        main_mod._session_manager = MagicMock()
        main_mod._session_metadata = None
        history = [{"role": "user", "content": "How many schools in Alameda?"}]
        with (
            patch("coa_serve.main._setup_streaming_session", AsyncMock(return_value=("s1", history))) as setup,
            patch("coa_serve.main._persist_streamed_turn", AsyncMock()) as persist,
            patch("coa_serve.main.resolve_principal", return_value=("u1", [])),
            patch("coa_serve.main.resolve_profile", return_value=_analyst_resolved_profile()),
        ):
            out = await _invoke_collect({"query": "What about Fresno County?", "namespace": "demo", "sessionId": "s1"})
        setup.assert_awaited_once()
        assert orch.resolve.call_args.kwargs["conversation_history"] == history
        assert out["sessionId"] == "s1"
        persist.assert_awaited_once()

    @patch("coa_serve.main._ensure_initialized")
    async def test_blocking_request_asking_for_a_session_gets_a_new_session_id(self, mock_init):
        import coa_serve.main as main_mod

        mock_init.return_value = None
        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=FULL_VISIBILITY)
        orch.resolve = AsyncMock(return_value=InvokeResponse(result=_sb_query_result()))
        main_mod._orchestrator = orch
        main_mod._session_manager = MagicMock()
        with (
            patch("coa_serve.main._setup_streaming_session", AsyncMock(return_value=("new-1", None))),
            patch("coa_serve.main._persist_streamed_turn", AsyncMock()) as persist,
            patch("coa_serve.main.resolve_principal", return_value=("u1", [])),
            patch("coa_serve.main.resolve_profile", return_value=_analyst_resolved_profile()),
        ):
            out = await _invoke_collect({"query": "total?", "namespace": "demo", "startSession": True})
        assert out["sessionId"] == "new-1"
        persist.assert_awaited_once()

    @pytest.mark.parametrize("session", [{"sessionId": "s1"}, {"startSession": True}])
    @patch("coa_serve.main._ensure_initialized")
    async def test_a_session_memory_cannot_read_is_one_fixed_500(self, mock_init, session):
        """Memory failing under an MCP session request: one 500 with the requestId and none of the error's text.

        Escaping the generator, the error's text would go out as the SDK's own event, with no statusCode.
        """
        import coa_serve.main as main_mod

        mock_init.return_value = None
        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=FULL_VISIBILITY)
        orch.resolve = AsyncMock(return_value=InvokeResponse(result=_sb_query_result()))
        main_mod._orchestrator = orch
        main_mod._session_manager = MagicMock()
        denied = "AccessDeniedException: arn:aws:bedrock-agentcore:us-east-1:111122223333:memory/m-x"
        main_mod._session_manager.create_or_resume = AsyncMock(side_effect=RuntimeError(denied))
        main_mod._session_metadata = None
        with (
            patch("coa_serve.main.resolve_principal", return_value=("u1", [])),
            patch("coa_serve.main.resolve_profile", return_value=_analyst_resolved_profile()),
        ):
            out = await _invoke_collect({"query": "total?", "namespace": "demo", "requestId": "r1", **session})
        assert out == {
            "error": "InternalError",
            "message": "Query resolution failed",
            "requestId": "r1",
            "statusCode": 500,
        }
        orch.resolve.assert_not_called()

    @pytest.mark.parametrize("stream", [False, True])
    @patch("coa_serve.main._ensure_initialized")
    async def test_a_memory_error_s_text_reaches_neither_the_answer_nor_any_log(self, mock_init, caplog, stream):
        """Through the real SDK call: bedrock-agentcore logs the ClientError's text before raising it."""
        import logging

        import boto3
        import coa_serve.main as main_mod
        import structlog.testing
        from bedrock_agentcore.memory import MemorySessionManager
        from botocore.exceptions import ClientError
        from coa_serve.session import SessionManager

        marker = "arn:aws:bedrock-agentcore:us-east-1:111122223333:memory/m-marker"
        sdk = MemorySessionManager(
            memory_id="m-1",
            boto3_session=boto3.Session(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x"),
        )
        sdk._data_plane_client = MagicMock()
        sdk._data_plane_client.list_events.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": f"not authorized on {marker}"}}, "ListEvents"
        )
        manager = SessionManager.__new__(SessionManager)
        manager._manager = sdk
        mock_init.return_value = None
        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=FULL_VISIBILITY)
        main_mod._orchestrator = orch
        main_mod._session_manager = manager
        main_mod._session_metadata = None
        payload = {"query": "total?", "namespace": "demo", "requestId": "r1", "sessionId": "s1", "stream": stream}
        with (
            caplog.at_level(logging.DEBUG),
            structlog.testing.capture_logs() as logs,
            patch("coa_serve.main.resolve_principal", return_value=("u1", [])),
            patch("coa_serve.main.resolve_profile", return_value=_analyst_resolved_profile()),
        ):
            out = await _invoke_collect(payload)
        assert marker not in repr(out)
        assert "500" in repr(out) and "Query resolution failed" in repr(out)
        sdk_errors = [
            record
            for record in caplog.records
            if record.name == "bedrock_agentcore.memory.session" and record.levelno >= logging.ERROR
        ]
        # The SDK still logs that the read failed, and only that.
        assert [(record.getMessage(), record.exc_info) for record in sdk_errors] == [
            ("Failed to get last K turns", None)
        ]
        setup = [entry for entry in logs if entry["event"].endswith("session_setup_failed")]
        assert [(entry["request_id"], entry["error_type"], entry["error_code"]) for entry in setup] == [
            ("r1", "ClientError", "AccessDeniedException")
        ]
        assert re.fullmatch(r"[\w.]+\.py:\w+:\d+", setup[0]["error_at"]), setup[0]
        assert "exc_info" not in setup[0] and marker not in repr(logs)

    @pytest.mark.parametrize("stream", [False, True])
    @patch("coa_serve.main._ensure_initialized")
    async def test_a_bug_in_session_setup_logs_where_it_failed(self, mock_init, stream):
        """A code bug is told apart from a denied call: the log names the frame that raised, not the text."""
        import coa_serve.main as main_mod
        import structlog.testing

        async def broken_setup(**_kwargs):
            raise KeyError("arn:aws:iam::111122223333:role/marker")

        mock_init.return_value = None
        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=FULL_VISIBILITY)
        main_mod._orchestrator = orch
        main_mod._session_manager = MagicMock()
        main_mod._session_metadata = None
        payload = {"query": "total?", "namespace": "demo", "requestId": "r1", "sessionId": "s1", "stream": stream}
        with (
            structlog.testing.capture_logs() as logs,
            patch("coa_serve.main._setup_streaming_session", broken_setup),
            patch("coa_serve.main.resolve_principal", return_value=("u1", [])),
            patch("coa_serve.main.resolve_profile", return_value=_analyst_resolved_profile()),
        ):
            await _invoke_collect(payload)
        [entry] = [entry for entry in logs if entry["event"].endswith("session_setup_failed")]
        assert entry["error_type"] == "KeyError" and "error_code" not in entry
        assert entry["error_at"].startswith("test_main.py:broken_setup:"), entry
        assert "marker" not in repr(logs)

    def test_the_memory_log_filter_changes_only_the_sdk_s_own_line(self):
        """The SDK's one line as 1.18.1 writes it, and no other line of that logger, a similar one included."""
        import logging

        from coa_serve.main import _MemoryReadErrorText

        def record(msg, *args):
            return logging.LogRecord("bedrock_agentcore.memory.session", logging.ERROR, __file__, 1, msg, args, None)

        exact = record("Failed to get last K turns: %s", "arn:aws:bedrock-agentcore:us-east-1:111122223333:memory/m")
        other = record("Failed to get last K turns for %s", "actor-1")
        assert _MemoryReadErrorText().filter(exact) and exact.getMessage() == "Failed to get last K turns"
        assert _MemoryReadErrorText().filter(other) and other.getMessage() == "Failed to get last K turns for actor-1"

    @patch("coa_serve.main._ensure_initialized")
    async def test_the_rendered_logs_of_a_memory_error_hold_none_of_its_text(self, mock_init, capfd):
        """As the service writes them (setup_logging's JSON lines), the SDK's line and serve's alike."""
        import boto3
        import coa_serve.main as main_mod
        from bedrock_agentcore.memory import MemorySessionManager
        from botocore.exceptions import ClientError
        from coa_serve.session import SessionManager

        marker = "arn:aws:bedrock-agentcore:us-east-1:111122223333:memory/m-rendered"
        sdk = MemorySessionManager(
            memory_id="m-1",
            boto3_session=boto3.Session(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x"),
        )
        sdk._data_plane_client = MagicMock()
        sdk._data_plane_client.list_events.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": f"not authorized on {marker}"}}, "ListEvents"
        )
        manager = SessionManager.__new__(SessionManager)
        manager._manager = sdk
        mock_init.return_value = None
        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=FULL_VISIBILITY)
        main_mod._orchestrator = orch
        main_mod._session_manager = manager
        main_mod._session_metadata = None
        # setup_logging's root handler took the stderr of the moment it ran (collection): point it at this
        # test's, so the SDK's rendered line is captured as well as serve's.
        import logging
        import sys

        handlers = [h for h in logging.getLogger().handlers if isinstance(h, logging.StreamHandler)]
        streams = [h.stream for h in handlers]
        for handler in handlers:
            handler.setStream(sys.stderr)
        try:
            with (
                patch("coa_serve.main.resolve_principal", return_value=("u1", [])),
                patch("coa_serve.main.resolve_profile", return_value=_analyst_resolved_profile()),
            ):
                await _invoke_collect({"query": "total?", "namespace": "demo", "requestId": "r1", "sessionId": "s1"})
        finally:
            for handler, stream in zip(handlers, streams, strict=True):
                handler.setStream(stream)
        written = "".join(capfd.readouterr())
        assert "Failed to get last K turns" in written and "blocking_session_setup_failed" in written, written
        assert marker not in written and "Traceback" not in written

    @patch("coa_serve.main._ensure_initialized")
    async def test_blocking_request_without_session_id_starts_no_session(self, mock_init):
        import coa_serve.main as main_mod

        mock_init.return_value = None
        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=FULL_VISIBILITY)
        orch.resolve = AsyncMock(return_value=InvokeResponse(result=_sb_query_result()))
        main_mod._orchestrator = orch
        main_mod._session_manager = MagicMock()
        with patch("coa_serve.main._setup_streaming_session", AsyncMock()) as setup:
            out = await _invoke_collect({"query": "total?", "namespace": "demo"})
        setup.assert_not_called()
        assert orch.resolve.call_args.kwargs["conversation_history"] is None
        assert "sessionId" not in out


_SPOOFED_PROFILE = {"userId": "x", "globalRoles": ["platform-admin"]}


def _analyst_resolved_profile():
    from coa_serve.role_resolver import ResolvedProfile

    return ResolvedProfile(user_id="analyst-1", resource_roles=[{"role": "data-analyst", "resourceUID": "demo"}])


def _assert_server_profile(orch) -> None:
    """``schema_visibility`` was asked about the server-resolved analyst, never the spoofed admin."""
    assert orch.schema_visibility.call_args is not None, "schema_visibility was not consulted"
    namespace, profile = orch.schema_visibility.call_args[0]
    assert namespace == "demo"
    assert profile["resourceRoles"] == [{"role": "data-analyst", "resourceUID": "demo"}]
    assert "platform-admin" not in str(profile)


class TestSchemaVisibilityUsesServerProfile:
    def _orch(self):
        import coa_serve.main as main_mod

        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=_sb_vis(False, False))
        orch.resolve = AsyncMock(return_value=InvokeResponse(result=_sb_query_result()))
        main_mod._orchestrator = orch
        main_mod._session_manager = None
        main_mod._session_metadata = None
        return orch

    @staticmethod
    def _gate():
        return patch(
            "coa_serve.main._authorize_namespace_access",
            new_callable=AsyncMock,
            return_value=(_analyst_resolved_profile(), None),
        )

    @patch("coa_serve.main._ensure_initialized")
    @pytest.mark.parametrize("stream", [False, True])
    async def test_query_paths(self, mock_init, stream):
        mock_init.return_value = None
        orch = self._orch()
        with self._gate():
            await _invoke_collect(
                {"query": "q", "namespace": "demo", "profile": dict(_SPOOFED_PROFILE), "stream": stream}
            )
        _assert_server_profile(orch)

    @patch("coa_serve.main._ensure_initialized")
    async def test_translate(self, mock_init):
        mock_init.return_value = None
        orch = self._orch()
        nl = AsyncMock()
        nl.translate.return_value = MagicMock(sparql=_SB_SPARQL, confidence=0.9, trace_steps=[])
        with self._gate(), patch("coa_serve.main._nl_to_sparql", nl):
            out = await _invoke_collect(
                {"action": "translate", "query": "o", "namespace": "demo", "profile": dict(_SPOOFED_PROFILE)}
            )
        assert out["sparqlQuery"] == ""
        _assert_server_profile(orch)

    @patch("coa_serve.main._ensure_initialized")
    async def test_graph_traverse(self, mock_init):
        mock_init.return_value = None
        orch = self._orch()
        orch._knowledge_retriever._graph.traverse_graph = AsyncMock(return_value=[])
        with self._gate():
            await _invoke_collect(
                {
                    "action": "graphTraverse",
                    "namespace": "demo",
                    "options": {"startUri": "urn:i:1"},
                    "profile": dict(_SPOOFED_PROFILE),
                }
            )
        _assert_server_profile(orch)


class TestSchemaBlindPublishedDuringResolve:
    """main publishes SCHEMA_BLIND (and the decision) for the resolution, then resets it."""

    @patch("coa_serve.main._ensure_initialized")
    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize(("vis", "blind"), [((False, False), True), ((True, False), True), ((True, True), False)])
    async def test_schema_blind_set_inside_resolve(self, mock_init, stream, vis, blind):
        import coa_serve.main as main_mod
        from coa_serve.schema_visibility import SCHEMA_BLIND, request_schema_visibility

        mock_init.return_value = None
        seen: dict = {}

        async def resolve(request, **kwargs):
            seen["blind"] = SCHEMA_BLIND.get()
            seen["vis"] = request_schema_visibility("demo")
            return InvokeResponse(result=_sb_query_result())

        orch = MagicMock()
        orch.schema_visibility = MagicMock(return_value=_sb_vis(*vis))
        orch.resolve = resolve
        main_mod._orchestrator = orch
        main_mod._session_manager = None
        main_mod._session_metadata = None
        await _invoke_collect({"query": "q", "namespace": "demo", "stream": stream})
        assert seen == {"blind": blind, "vis": _sb_vis(*vis)}
        assert SCHEMA_BLIND.get() is False and request_schema_visibility("demo") is None


class TestReplayVisibilityAndSessionActions:
    async def test_replay_visibility_positive_control_unpatched(self):
        """A steward replays with full visibility; the injected profile carries the steward role."""
        import coa_serve.main as main_mod
        from coa_serve.role_resolver import ResolvedProfile

        seen: dict = {}

        def schema_visibility(namespace, profile):
            seen["args"] = (namespace, dict(profile))
            return _sb_vis(True, True)

        orch = MagicMock()
        orch.schema_visibility = schema_visibility
        main_mod._orchestrator = orch
        steward = ResolvedProfile(user_id="u", resource_roles=[{"role": "data-steward", "resourceUID": "demo"}])
        with patch("coa_serve.main.resolve_profile", return_value=steward) as mock_resolve:
            vis = await main_mod._replay_visibility({}, "demo", "u", None, [])
        assert vis == SchemaVisibility(True, True)
        assert mock_resolve.call_args.kwargs["namespace"] == "demo"
        namespace, profile = seen["args"]
        assert namespace == "demo"
        assert profile["resourceRoles"] == [{"role": "data-steward", "resourceUID": "demo"}]

    async def test_replay_visibility_no_user_is_blind(self):
        import coa_serve.main as main_mod

        orch = MagicMock()
        main_mod._orchestrator = orch
        with (
            patch("coa_serve.main.resolve_principal", return_value=(None, [])),
            patch("coa_serve.main.resolve_profile") as mock_resolve,
        ):
            vis = await main_mod._replay_visibility({}, "demo", None, None, [])
        assert vis == SchemaVisibility(False, False)
        mock_resolve.assert_not_called()
        orch.schema_visibility.assert_not_called()

    @staticmethod
    def _stored_turn():
        return [
            {"role": "user", "content": "how many?"},
            {
                "role": "assistant",
                "content": f"see {_SB_CLASS} in {_SB_TABLE}",
                "metadata": {
                    "queryUsed": _SB_SQL,
                    "sparqlGenerated": _SB_SPARQL,
                    "metadata": {"retrieved_tables": [_SB_TABLE]},
                    "trace": [{"step": "s", "detail": _SB_TABLE}],
                    "resultRows": [{"v": _SB_CLASS}],
                },
            },
        ]

    @patch("coa_serve.main._ensure_initialized")
    async def test_get_recent_session_is_rescrubbed(self, mock_init):
        import coa_serve.main as main_mod

        mock_init.return_value = None
        main_mod._orchestrator = MagicMock()
        main_mod._session_manager = MagicMock()
        main_mod._session_metadata = MagicMock()
        recent = {"sessionId": "s1", "namespace": "demo", "messages": self._stored_turn(), "statusCode": 200}
        with (
            patch("coa_serve.main.handle_get_recent_session", AsyncMock(return_value=recent)),
            patch("coa_serve.main._replay_access", AsyncMock(return_value=(_sb_vis(False, False), False))) as mock_vis,
        ):
            out = await _invoke_collect({"action": "getRecentSession", "profile": {"userId": "u"}})
        assert mock_vis.await_args[0][1] == "demo"
        assert _sb_leaks(out) == []
        assert out["messages"][0] == {"role": "user", "content": "how many?"}
        assert out["messages"][1]["metadata"]["trace"] == [{"step": "s"}]

    @patch("coa_serve.main._ensure_initialized")
    async def test_get_recent_session_full_visibility_positive_control(self, mock_init):
        import coa_serve.main as main_mod

        mock_init.return_value = None
        main_mod._orchestrator = MagicMock()
        main_mod._session_manager = MagicMock()
        main_mod._session_metadata = MagicMock()
        recent = {"sessionId": "s1", "namespace": "demo", "messages": self._stored_turn(), "statusCode": 200}
        with (
            patch("coa_serve.main.handle_get_recent_session", AsyncMock(return_value=recent)),
            patch("coa_serve.main._replay_access", AsyncMock(return_value=(_sb_vis(True, True), False))),
        ):
            out = await _invoke_collect({"action": "getRecentSession", "profile": {"userId": "u"}})
        assert set(_sb_leaks(out)) == {_SB_TABLE, _SB_CLASS}

    @patch("coa_serve.main._ensure_initialized")
    async def test_session_history_without_namespace_uses_stored_namespace(self, mock_init):
        import coa_serve.main as main_mod

        mock_init.return_value = None
        main_mod._orchestrator = MagicMock()
        main_mod._session_manager = MagicMock()
        main_mod._session_metadata = MagicMock()
        main_mod._session_metadata.get_session_namespace = AsyncMock(return_value="stored-ns")
        history = {"sessionId": "s1", "messages": self._stored_turn(), "statusCode": 200}
        with (
            patch("coa_serve.main.handle_get_session_history", AsyncMock(return_value=history)),
            patch("coa_serve.main._replay_access", AsyncMock(return_value=(_sb_vis(False, False), False))) as mock_vis,
        ):
            out = await _invoke_collect({"action": "getSessionHistory", "sessionId": "s1", "profile": {"userId": "u"}})
        main_mod._session_metadata.get_session_namespace.assert_awaited_once()
        assert main_mod._session_metadata.get_session_namespace.await_args[0][1] == "s1"
        assert mock_vis.await_args[0][1] == "stored-ns"
        assert _sb_leaks(out) == []


@pytest.mark.unit
class TestHandleKbSearchCommittedRuns:
    """KBSearch returns only committed runs and fails rather than guess."""

    @pytest.mark.asyncio
    async def test_handle_kb_search_unreadable_source_list_raises_502(self):
        from coa_serve.exceptions import DataSourceUnavailableError
        from coa_serve.main import _handle_kb_search
        from coa_serve.tier3.vector_retriever import ChunkSearchResults

        vector_retriever = AsyncMock()
        vector_retriever.search.return_value = ChunkSearchResults([], source_inventory_unavailable=True)
        bedrock_client = AsyncMock()
        bedrock_client.embed.return_value = [0.1, 0.2]
        mock_orchestrator = MagicMock()
        mock_orchestrator._knowledge_retriever._vector = vector_retriever
        mock_orchestrator._bedrock_client = bedrock_client

        with (
            patch("coa_serve.main._orchestrator", mock_orchestrator),
            pytest.raises(
                DataSourceUnavailableError, match="Document sources for this namespace are unavailable"
            ) as raised,
        ):
            await _handle_kb_search({"query": "evidence", "namespace": "test-ns"}, "req-1")

        assert raised.value.status_code == 502
