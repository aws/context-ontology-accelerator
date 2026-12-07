# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Contract tests for strict MCP discovery results."""

from __future__ import annotations

import json

import pytest
from coa_mcp import server
from coa_mcp.clients.lambda_client import LambdaApiError, LambdaInvokeError
from coa_mcp.contracts import (
    ResultNormalizationError,
    SemanticErrorModel,
    normalize_describe_schema,
    normalize_graph_traversal,
    normalize_list_metrics,
    normalize_list_namespaces,
    normalize_query,
    normalize_rag_retrieval,
    normalize_translate_sparql,
    semantic_error_result,
)
from pydantic import ValidationError


async def _resolved_caller(*args, **kwargs):
    return server.CallerIdentity("alice", None, ["sales"], ["viewer"], {}), {"namespace": "sales"}


@pytest.mark.unit
def test_semantic_error_rejects_undeclared_fields():
    schema = SemanticErrorModel.model_json_schema()
    assert schema["additionalProperties"] is False
    for field in (
        "backendDetail",
        "exception",
        "authorization",
        "policy",
        "principal",
        "role",
        "retryable",
        "unknown",
    ):
        with pytest.raises(ValidationError):
            SemanticErrorModel.model_validate(
                {
                    "code": "INTERNAL_ERROR",
                    "message": "The request could not be completed.",
                    field: "forbidden",
                }
            )


@pytest.mark.unit
def test_semantic_error_allows_optional_existing_correlation_id():
    payload = SemanticErrorModel.model_validate(
        {
            "code": "SERVICE_UNAVAILABLE",
            "message": "The service is unavailable.",
            "correlationId": "request-123",
        }
    )
    assert payload.correlationId == "request-123"


@pytest.mark.unit
def test_result_builder_preserves_text_and_structured_parity():
    result = semantic_error_result("NAMESPACE_UNAVAILABLE")
    assert result.isError is True
    assert json.loads(result.content[0].text) == result.structuredContent["result"]


@pytest.mark.unit
def test_list_metrics_empty_requires_terminal_page():
    terminal = normalize_list_metrics({"metrics": [], "namespace": "sales"})
    paginated = normalize_list_metrics({"metrics": [], "nextToken": "cursor"})
    populated = normalize_list_metrics({"metrics": [{"name": "Revenue"}]})
    populated_model_view = normalize_list_metrics({"metrics": [], "models": [{"name": "Revenue"}]})
    models_only = normalize_list_metrics({"models": [{"name": "paid_with", "kind": "fragment"}]})
    assert models_only["state"] == "OK" and "metrics" not in models_only
    assert normalize_list_metrics({"models": []})["state"] == "EMPTY"
    assert terminal["state"] == "EMPTY"
    assert paginated["state"] == "OK"
    assert paginated["nextToken"] == "cursor"
    assert populated["state"] == "OK"
    assert populated_model_view["state"] == "OK"


@pytest.mark.unit
def test_list_namespaces_empty_requires_terminal_page():
    assert normalize_list_namespaces({"namespaces": []})["state"] == "EMPTY"
    assert normalize_list_namespaces({"namespaces": [], "nextToken": "cursor"})["state"] == "OK"
    assert normalize_list_namespaces({"namespaces": [{"namespaceId": "ns-1"}]})["state"] == "OK"


@pytest.mark.unit
def test_list_namespaces_rejects_malformed_backend_result():
    with pytest.raises(ResultNormalizationError, match="no namespaces list"):
        normalize_list_namespaces({"namespaces": None})


@pytest.mark.unit
def test_describe_schema_empty_is_explicit():
    assert normalize_describe_schema({"classes": [], "ontologyVersion": "v1"})["state"] == "EMPTY"
    assert normalize_describe_schema({"classes": [{"uri": "urn:c:Order"}]})["state"] == "OK"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("normalizer", "payload"),
    [
        (normalize_list_metrics, {}),
        (normalize_list_metrics, {"metrics": None}),
        (normalize_list_metrics, {"models": None}),
        (normalize_describe_schema, {}),
        (normalize_describe_schema, {"classes": "not-a-list"}),
    ],
)
def test_malformed_payload_is_not_classified_empty(normalizer, payload):
    with pytest.raises(ValueError):
        normalizer(payload)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_registered_discovery_tools_publish_result_union_schema():
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    assert set(tools) >= {"list_namespaces", "list_metrics", "describe_schema"}
    for name in ("list_namespaces", "list_metrics", "describe_schema"):
        schema = tools[name].outputSchema
        assert schema["type"] == "object"
        assert schema["required"] == ["result"]
        result_schema = schema["properties"]["result"]
        assert len(result_schema["anyOf"]) == 2
        assert {"$ref": "#/$defs/SemanticErrorModel"} in result_schema["anyOf"]
        assert schema["$defs"]["SemanticErrorModel"]["additionalProperties"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_all_registered_tools_publish_result_union_schema():
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    for name in (
        "list_namespaces",
        "list_metrics",
        "describe_schema",
        "query",
        "translate_sparql",
        "rag_retrieval",
        "graph_traversal",
    ):
        schema = tools[name].outputSchema
        assert schema["type"] == "object"
        assert schema["required"] == ["result"]
        result_schema = schema["properties"]["result"]
        assert len(result_schema["anyOf"]) == 2
        assert {"$ref": "#/$defs/SemanticErrorModel"} in result_schema["anyOf"]
        assert schema["$defs"]["SemanticErrorModel"]["additionalProperties"] is False


@pytest.mark.unit
def test_query_state_uses_explicit_rows_and_supporting_content():
    assert normalize_query({"result": {"resultRows": [{"n": 1}]}})["state"] == "OK"
    assert normalize_query({"result": {"resultRows": []}})["state"] == "EMPTY"
    assert normalize_query({"result": {"resultRows": [], "supportingContent": [{"text": "evidence"}]}})["state"] == "OK"
    assert normalize_query({"result": {"answer": 0}})["state"] == "OK"


@pytest.mark.unit
def test_translate_sparql_withheld_value_remains_successful():
    assert normalize_translate_sparql({"sparqlQuery": ""})["state"] == "OK"


@pytest.mark.unit
def test_rag_retrieval_state_uses_chunks():
    assert normalize_rag_retrieval({"chunks": []})["state"] == "EMPTY"
    assert normalize_rag_retrieval({"chunks": [{"text": "evidence"}]})["state"] == "OK"


@pytest.mark.unit
def test_graph_traversal_state_uses_pre_suppression_graph():
    assert normalize_graph_traversal({"entities": [], "relationships": []})["state"] == "EMPTY"
    assert normalize_graph_traversal({"entities": [{"uri": "urn:c:1"}], "relationships": []})["state"] == "OK"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("normalizer", "payload"),
    [
        (normalize_query, {}),
        (normalize_translate_sparql, {}),
        (normalize_rag_retrieval, {}),
        (normalize_graph_traversal, {}),
    ],
)
def test_malformed_execution_payload_has_typed_backend_origin(normalizer, payload):
    with pytest.raises(ResultNormalizationError):
        normalizer(payload)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "delegate", "arguments", "payload", "expected_state"),
    [
        ("query", "execute_query", {"query": "q", "namespaceId": "sales"}, {"result": {"resultRows": []}}, "EMPTY"),
        (
            "translate_sparql",
            "execute_translate_sparql",
            {"query": "q", "namespaceId": "sales"},
            {"sparqlQuery": ""},
            "OK",
        ),
        ("rag_retrieval", "execute_rag_retrieval", {"query": "q", "namespaceId": "sales"}, {"chunks": []}, "EMPTY"),
        (
            "graph_traversal",
            "execute_graph_traversal",
            {"startUri": "urn:c:1", "namespaceId": "sales"},
            {"entities": [{"uri": "urn:c:1"}], "relationships": []},
            "OK",
        ),
    ],
)
async def test_registered_execution_tool_path_preserves_success_contract(
    monkeypatch, tool, delegate, arguments, payload, expected_state
):
    monkeypatch.setattr(server.config, "auth_enabled", False)
    monkeypatch.setattr(server, "_get_cm_client", lambda: object())
    monkeypatch.setattr(server, "_resolve_caller_and_profile", _resolved_caller)

    async def successful(*args, **kwargs):
        return payload

    monkeypatch.setattr(server.execution, delegate, successful)
    result = await server.mcp.call_tool(tool, arguments)
    assert result.isError is False
    assert result.structuredContent["result"]["state"] == expected_state
    assert json.loads(result.content[0].text) == result.structuredContent["result"]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "delegate", "arguments"),
    [
        ("query", "execute_query", {"query": "q", "namespaceId": "secret"}),
        ("translate_sparql", "execute_translate_sparql", {"query": "q", "namespaceId": "secret"}),
        ("rag_retrieval", "execute_rag_retrieval", {"query": "q", "namespaceId": "secret"}),
        ("graph_traversal", "execute_graph_traversal", {"startUri": "urn:c:1", "namespaceId": "secret"}),
    ],
)
async def test_registered_execution_tool_path_preserves_sanitized_semantic_error(
    monkeypatch, tool, delegate, arguments
):
    monkeypatch.setattr(server.config, "auth_enabled", False)
    monkeypatch.setattr(server, "_get_cm_client", lambda: object())
    monkeypatch.setattr(server, "_resolve_caller_and_profile", _resolved_caller)

    async def unavailable(*args, **kwargs):
        raise server.ContextManagerError(403, "sensitive forbidden namespace detail")

    monkeypatch.setattr(server.execution, delegate, unavailable)
    result = await server.mcp.call_tool(tool, arguments)
    assert result.isError is True
    assert result.structuredContent["result"]["code"] == "NAMESPACE_UNAVAILABLE"
    assert result.structuredContent["result"]["message"] == "The namespace is unavailable."
    assert result.structuredContent["result"]["correlationId"]
    assert json.loads(result.content[0].text) == result.structuredContent["result"]
    assert "sensitive forbidden namespace detail" not in result.content[0].text
    assert not result.content[0].text.startswith("Error executing tool")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "delegate", "arguments"),
    [
        ("query", "execute_query", {"query": "q", "namespaceId": "sales"}),
        ("translate_sparql", "execute_translate_sparql", {"query": "q", "namespaceId": "sales"}),
        ("rag_retrieval", "execute_rag_retrieval", {"query": "q", "namespaceId": "sales"}),
        ("graph_traversal", "execute_graph_traversal", {"startUri": "urn:c:1", "namespaceId": "sales"}),
    ],
)
async def test_malformed_registered_execution_result_is_internal_error(monkeypatch, tool, delegate, arguments):
    monkeypatch.setattr(server.config, "auth_enabled", False)
    monkeypatch.setattr(server, "_get_cm_client", lambda: object())
    monkeypatch.setattr(server, "_resolve_caller_and_profile", _resolved_caller)

    async def malformed(*args, **kwargs):
        return {}

    monkeypatch.setattr(server.execution, delegate, malformed)
    result = await server.mcp.call_tool(tool, arguments)
    assert result.isError is True
    assert result.structuredContent["result"]["code"] == "INTERNAL_ERROR"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_registered_tool_path_preserves_structured_success(monkeypatch):
    monkeypatch.setattr(server.config, "auth_enabled", False)
    monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
    monkeypatch.setattr(server, "_resolve_caller_and_profile", _resolved_caller)

    async def populated(*args, **kwargs):
        return {"metrics": [{"name": "Revenue"}], "namespace": "sales"}

    monkeypatch.setattr(server.discovery, "list_metrics", populated)
    result = await server.mcp.call_tool("list_metrics", {"namespaceId": "sales"})
    assert result.isError is False
    assert result.structuredContent["result"]["state"] == "OK"
    assert json.loads(result.content[0].text) == result.structuredContent["result"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_registered_tool_path_preserves_semantic_error(monkeypatch):
    monkeypatch.setattr(server.config, "auth_enabled", False)
    monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
    monkeypatch.setattr(server, "_resolve_caller_and_profile", _resolved_caller)

    async def unavailable(*args, **kwargs):
        raise LambdaApiError(404, "sensitive missing-namespace detail")

    monkeypatch.setattr(server.discovery, "list_metrics", unavailable)
    result = await server.mcp.call_tool("list_metrics", {"namespaceId": "secret-namespace"})
    assert result.isError is True
    assert result.structuredContent == {
        "result": {
            "code": "NAMESPACE_UNAVAILABLE",
            "message": "The namespace is unavailable.",
        }
    }
    assert json.loads(result.content[0].text) == result.structuredContent["result"]
    assert not result.content[0].text.startswith("Error executing tool")
    assert "sensitive missing-namespace detail" not in result.content[0].text


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404])
async def test_missing_and_forbidden_lambda_states_are_indistinguishable(monkeypatch, status_code):
    monkeypatch.setattr(server.config, "auth_enabled", False)
    monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
    monkeypatch.setattr(server, "_resolve_caller_and_profile", _resolved_caller)

    async def unavailable(*args, **kwargs):
        raise LambdaApiError(status_code, f"sensitive backend body for {status_code}")

    monkeypatch.setattr(server.discovery, "list_metrics", unavailable)
    result = await server.list_metrics(None, "secret-namespace")
    assert result.isError is True
    assert result.structuredContent == {
        "result": {
            "code": "NAMESPACE_UNAVAILABLE",
            "message": "The namespace is unavailable.",
        }
    }
    assert "sensitive" not in result.content[0].text
    assert str(status_code) not in result.content[0].text


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["list_metrics", "describe_schema"])
async def test_authorization_service_failure_preserves_typed_origin(monkeypatch, tool):
    async def unavailable(*args, **kwargs):
        raise server.GrantResolutionError("sensitive authorization outage", status_code=503)

    monkeypatch.setattr(server, "_resolve_caller_and_profile", unavailable)
    result = await getattr(server, tool)(None, "sales")
    assert result.isError is True
    assert result.structuredContent == {
        "result": {
            "code": "SERVICE_UNAVAILABLE",
            "message": "The service is unavailable.",
        }
    }
    assert "sensitive authorization outage" not in result.content[0].text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_lambda_transport_failure_is_sanitized(monkeypatch):
    monkeypatch.setattr(server.config, "auth_enabled", False)
    monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
    monkeypatch.setattr(server, "_resolve_caller_and_profile", _resolved_caller)
    diagnostics: dict = {}

    def capture_warning(event, **kwargs):
        diagnostics["event"] = event
        diagnostics.update(kwargs)

    monkeypatch.setattr(server.logger, "warning", capture_warning)

    async def unavailable(*args, **kwargs):
        raise LambdaInvokeError("secret transport detail")

    monkeypatch.setattr(server.discovery, "describe_schema", unavailable)
    result = await server.describe_schema(None, "sales")
    assert result.isError is True
    assert result.structuredContent["result"]["code"] == "SERVICE_UNAVAILABLE"
    assert "secret transport detail" not in result.content[0].text
    assert diagnostics["boundary"] == "lambda_invoke"
    assert diagnostics["error_type"] == "LambdaInvokeError"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_lambda_api_failure_retains_authorized_diagnostics_without_inventing_correlation(monkeypatch):
    monkeypatch.setattr(server.config, "auth_enabled", True)
    monkeypatch.setattr(server, "_get_lambda_client", lambda: object())
    monkeypatch.setattr(server, "_extract_bearer_token", lambda ctx: "token")
    caller = server.CallerIdentity(
        user_id="alice",
        agent_id=None,
        namespaces=["sales"],
        roles=["viewer"],
        raw_claims={},
    )

    async def resolved(*args, **kwargs):
        return caller, {"namespace": "sales"}

    diagnostics: dict = {}
    audit: dict = {}

    def capture_warning(event, **kwargs):
        diagnostics["event"] = event
        diagnostics.update(kwargs)

    def capture_audit(captured_caller, tool, namespace, **kwargs):
        audit.update(caller=captured_caller, tool=tool, namespace=namespace, **kwargs)

    async def unavailable(*args, **kwargs):
        raise LambdaApiError(503, "sensitive backend outage detail")

    monkeypatch.setattr(server, "_resolve_caller_and_profile", resolved)
    monkeypatch.setattr(server.logger, "warning", capture_warning)
    monkeypatch.setattr(server, "log_tool_invocation", capture_audit)
    monkeypatch.setattr(server.discovery, "describe_schema", unavailable)

    result = await server.describe_schema(None, "sales")

    assert result.isError is True
    assert result.structuredContent == {
        "result": {
            "code": "SERVICE_UNAVAILABLE",
            "message": "The service is unavailable.",
        }
    }
    assert "correlationId" not in result.structuredContent["result"]
    assert "sensitive backend outage detail" not in result.content[0].text
    assert diagnostics == {
        "event": "describe_schema_lambda_api_failed",
        "namespace": "sales",
        "boundary": "lambda_api",
        "error_type": "LambdaApiError",
        "status": 503,
    }
    assert audit["caller"] is caller
    assert audit["tool"] == "describe_schema"
    assert audit["namespace"] == "sales"
    assert audit["success"] is False
    assert "sensitive backend outage detail" in audit["error"]
