# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Model tools use current REST routes, real role policies and independent schema rights."""

from __future__ import annotations

import inspect
import json
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from coa_mcp import server
from coa_mcp.auth.grant_resolver import TOOL_CEDAR_ACTION, TOOL_CEDAR_RESOURCE_TYPE, GrantResolutionError
from coa_mcp.clients.lambda_client import LambdaApiError, LambdaClient, LambdaInvokeError
from coa_mcp.contracts import DeleteMetricResourceResultModel
from coa_mcp.tools import metrics as metric_tools
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent
from pydantic import ValidationError

from .test_metric_tools import DEFINITION, _authorize, _caller

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

DOCUMENTS = [{"kind": "dataset", "key": "households", "document": {"name": "households"}}]
MODEL = {"dataSourceId": "graph-1", "documents": DOCUMENTS, "documentFormat": "governed-documents"}
COUNT = {"entity": "household", "read": "count"}
UPLOAD = {"dataSourceId": "graph-1", "documents": DOCUMENTS}
PAGE = {"maxResults": 2, "nextToken": "page"}
LEGACY = {"view": "metrics"}
SPECS: list[tuple[str, str, str, dict[str, Any], dict[str, Any] | None, dict[str, str] | None]] = [
    ("get_metric_catalog", "GET", "/evaluate-metrics/catalog", {}, None, None),
    ("evaluate_metrics", "POST", "/evaluate-metrics", COUNT, COUNT, None),
    ("validate_metric_model", "POST", "/import-metrics", UPLOAD, {**MODEL, "dryRun": True}, None),
    ("import_metric_model", "POST", "/import-metrics", UPLOAD, MODEL, None),
    ("list_segments", "GET", "/segments", PAGE, None, {"maxResults": "2", "nextToken": "page"}),
    ("get_segment", "GET", "/segments/{segmentId}", {"segmentId": "seg_1"}, None, None),
    ("delete_segment", "DELETE", "/segments/{segmentId}", {"segmentId": "s" * 128}, None, None),
    ("delete_metric", "DELETE", "/metrics/{name}", {"name": "household_total"}, None, None),
    ("delete_metric", "DELETE", "/metrics/{name}", {"name": "household_total", "view": "metrics"}, None, LEGACY),
]
READS = {"get_metric_catalog", "evaluate_metrics", "list_segments", "get_segment"}
TOOLS = list(dict.fromkeys(spec[0] for spec in SPECS))
SPEC_IDS = [spec[0] + ("-view" if "view" in spec[3] else "") for spec in SPECS]


def _backend(monkeypatch: pytest.MonkeyPatch, visibility: dict[str, bool], **expected: Any) -> AsyncMock:
    client = AsyncMock()
    client.invoke_api.return_value = {"status": "ok"}
    monkeypatch.setattr(metric_tools, "METRIC_SERVICE_LAMBDA", "metric-api")
    monkeypatch.setattr(server, "_get_lambda_client", lambda: client)
    monkeypatch.setattr(server, "_extract_bearer_token", lambda ctx: "token")

    async def resolve(namespace: str, ctx: Any, **kwargs: Any) -> tuple[Any, dict[str, Any]]:
        if expected:
            assert kwargs == expected
        return _caller(), {"schemaVisibility": visibility}

    monkeypatch.setattr(server, "_resolve_caller_and_profile", resolve)
    return client


def _no_backend(monkeypatch: pytest.MonkeyPatch) -> Mock:
    backend = Mock(side_effect=AssertionError("backend must not be contacted"))
    monkeypatch.setattr(server, "_get_lambda_client", backend)
    return backend


@pytest.mark.parametrize("name,method,suffix,arguments,body,query", SPECS, ids=SPEC_IDS)
@pytest.mark.parametrize("source_right,ontology_right", [(False, False), (True, False), (False, True), (True, True)])
async def test_model_tools_send_current_routes_identity_and_both_schema_flags(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    method: str,
    suffix: str,
    arguments: dict[str, Any],
    body: dict[str, Any] | None,
    query: dict[str, str] | None,
    source_right: bool,
    ontology_right: bool,
) -> None:
    monkeypatch.setattr(server.config, "auth_enabled", True)
    client = _backend(
        monkeypatch,
        {"viewSource": source_right, "viewOntology": ontology_right},
        cedar_action="readMetric" if name in READS else "manageMetric",
        cedar_resource_type="Metric",
        require_metric_identity=True,
    )
    expected = {} if method == "DELETE" else {"status": "ok"}
    client.invoke_api.return_value = expected
    assert (await getattr(server, name)(None, "sales", **arguments)).structuredContent == {"result": expected}
    sent = client.invoke_api.call_args.kwargs
    assert sent["method"] == method
    assert sent["resource"] == "/namespaces/{namespaceId}" + suffix
    assert sent.get("body") == body and sent.get("query_params") == query
    path_ids = {k: arguments[k] for k in ("segmentId", "name") if k in arguments}  # never the view
    assert sent["path_params"] == {"namespaceId": "sales", **path_ids}
    assert sent["bearer_token"] == "token"
    assert sent["authorizer_context"]["principalId"] == "alice"
    assert sent["authorizer_context"]["canViewSource"] == str(source_right).lower()
    assert sent["authorizer_context"]["canViewOntology"] == str(ontology_right).lower()


@pytest.mark.parametrize("tool", TOOLS)
async def test_model_tools_authorize_as_the_current_rest_operation(tool: str) -> None:
    assert TOOL_CEDAR_ACTION[tool] == ("readMetric" if tool in READS else "manageMetric")
    assert TOOL_CEDAR_RESOURCE_TYPE[tool] == "Metric"
    assert (await _authorize(tool, "data-steward")).namespace == "sales"
    if tool in READS:
        assert (await _authorize(tool, "data-analyst")).namespace == "sales"
    else:
        with pytest.raises(GrantResolutionError, match="denied"):
            await _authorize(tool, "data-analyst")


@pytest.mark.parametrize("status", ["ARCHIVED", "DELETING"])
@pytest.mark.parametrize("tool", sorted(set(TOOLS) - READS))
async def test_model_mutations_refuse_inactive_namespaces(tool: str, status: str) -> None:
    with pytest.raises(GrantResolutionError, match="denied"):
        await _authorize(tool, "data-steward", status)


@pytest.mark.parametrize("name,arguments", [(spec[0], spec[3]) for spec in SPECS], ids=SPEC_IDS)
async def test_model_tools_refuse_auth_disabled_before_any_backend(
    monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict[str, Any]
) -> None:
    monkeypatch.setattr(server.config, "auth_enabled", False)
    backend = _no_backend(monkeypatch)
    with pytest.raises(ValueError, match="403: Access denied"):
        await getattr(server, name)(None, "sales", **arguments)
    backend.assert_not_called()


@pytest.mark.parametrize("tool", ["get_segment", "delete_segment"])
@pytest.mark.parametrize("segment_id", ["", "../secret", "two words", "é", None])
async def test_segment_ids_are_refused_before_backend_access(
    monkeypatch: pytest.MonkeyPatch, tool: str, segment_id: str | None
) -> None:
    backend = _no_backend(monkeypatch)
    with pytest.raises(ValueError, match="segmentId must contain only letters, digits or underscores"):
        await getattr(server, tool)(None, "sales", segment_id)
    backend.assert_not_called()


async def test_long_stored_segment_id_is_readable_but_cannot_be_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.config, "auth_enabled", True)
    app = FastMCP(name="segments")
    server.register_metric_tools(app, writes=True)
    client = _backend(monkeypatch, {"viewSource": True, "viewOntology": True})
    arguments = {"namespaceId": "sales", "segmentId": "s" * 129}
    await app.call_tool("get_segment", arguments)
    assert client.invoke_api.call_args.kwargs["path_params"] == arguments
    with pytest.raises(ToolError, match="segmentId must be at most 128 characters"):
        await app.call_tool("delete_segment", arguments)
    client.invoke_api.assert_awaited_once()


async def test_invocation_failure_does_not_expose_backend_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _backend(monkeypatch, {"viewSource": False, "viewOntology": False})
    client.invoke_api.side_effect = LambdaInvokeError("stack trace with secret bucket and credentials")
    audit = Mock()
    monkeypatch.setattr(server, "log_tool_invocation", audit)
    with pytest.raises(ValueError, match="^metric-service unavailable$"):
        await server.get_metric_catalog(None, "sales")
    assert audit.call_args.kwargs["error"] == "metric-service unavailable"


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("get_metric", {"name": "revenue"}),
        ("create_metric", DEFINITION),
        ("update_metric", DEFINITION),
        ("validate_metric", DEFINITION),
        ("compile_metrics", COUNT),
        *((spec[0], spec[3]) for spec in SPECS),
    ],
)
async def test_metric_tool_returns_backend_object_and_matching_text(
    monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict[str, Any]
) -> None:
    client = _backend(monkeypatch, {})
    payload = {
        "get_metric": {"metric": DEFINITION},
        "create_metric": {"metric": DEFINITION, "warnings": []},
        "update_metric": {"metric": DEFINITION, "warnings": []},
        "validate_metric": {"warnings": []},
        "compile_metrics": {"status": "refused", "code": "undeclared_field"},
        "get_metric_catalog": {"entities": [], "segments": [], "metrics": []},
        "evaluate_metrics": {"status": "ok", "value": 0},
        "validate_metric_model": {"documentFormat": "governed-documents", "result": {"validation": {"valid": True}}},
        "import_metric_model": {
            "documentFormat": "governed-documents",
            "result": {"governedDocuments": {"imported": 1, "refused": []}},
        },
        "list_segments": {"segments": []},
        "get_segment": {
            "segment": {"segmentId": "seg_1", "name": "active", "revision": 1, "parameters": [], "presets": []}
        },
        "delete_segment": {},
        "delete_metric": {},
    }[name]
    client.invoke_api.return_value = payload
    app = FastMCP("metrics")
    server.register_metric_tools(app, writes=True)
    tool = next(tool for tool in await app.list_tools() if tool.name == name)
    is_delete = name in {"delete_segment", "delete_metric"}
    if is_delete:
        assert tool.outputSchema == DeleteMetricResourceResultModel.model_json_schema()
        assert tool.outputSchema and tool.outputSchema["additionalProperties"] is False
        assert tool.outputSchema["required"] == ["result"]
        assert set(tool.outputSchema["properties"]) == {"result"}
        with pytest.raises(ValidationError):
            DeleteMetricResourceResultModel.model_validate({"result": {"unexpected": True}})
    else:
        assert tool.outputSchema is None
    async with create_connected_server_and_client_session(app) as session:
        result = await session.call_tool(name, {"namespaceId": "sales", **arguments})
    call = client.invoke_api.call_args
    bound = inspect.signature(LambdaClient.invoke_api).bind(client, *call.args, **call.kwargs)
    bound.apply_defaults()
    assert bound.arguments["discard_success_body"] is is_delete
    assert result.structuredContent == {"result": payload}
    assert result.content == [TextContent(type="text", text=json.dumps(payload, indent=2))]


DELETE_CASES = [("delete_metric", {"name": "revenue"}), ("delete_segment", {"segmentId": "seg_1"})]


@pytest.mark.parametrize("name,arguments", DELETE_CASES)
@pytest.mark.parametrize("status,raw_body", [(200, '{"deleted": true}'), (200, "null"), (204, "")])
async def test_delete_discards_success_body(
    monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict[str, str], status: int, raw_body: str
) -> None:
    _backend(monkeypatch, {})
    transport = Mock(return_value=(False, json.dumps({"statusCode": status, "body": raw_body})))
    monkeypatch.setattr("coa_mcp.clients.lambda_client.boto3.client", Mock())
    backend = LambdaClient(region="us-east-1")
    monkeypatch.setattr(backend, "_invoke_sync", transport)
    monkeypatch.setattr(server, "_get_lambda_client", lambda: backend)
    app = FastMCP("metrics")
    server.register_metric_tools(app, writes=True)
    async with create_connected_server_and_client_session(app) as session:
        result = await session.call_tool(name, {"namespaceId": "sales", **arguments})
    transport.assert_called_once()
    assert result.isError is False
    assert result.structuredContent == {"result": {}}
    assert result.content == [TextContent(type="text", text="{}")]


@pytest.mark.parametrize("name,arguments", DELETE_CASES)
@pytest.mark.parametrize(
    "status,detail,expected", [(409, "in_use", "in_use"), (500, "backend detail", "internal error")]
)
async def test_delete_preserves_service_error(
    monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict[str, str], status: int, detail: str, expected: str
) -> None:
    backend = _backend(monkeypatch, {})
    backend.invoke_api.side_effect = LambdaApiError(status, detail)
    app = FastMCP("metrics")
    server.register_metric_tools(app, writes=True)
    async with create_connected_server_and_client_session(app) as session:
        result = await session.call_tool(name, {"namespaceId": "sales", **arguments})
    backend.invoke_api.assert_awaited_once()
    assert result.isError is True
    assert result.structuredContent is None
    assert result.content == [
        TextContent(type="text", text=f"Error executing tool {name}: metric-service {status}: {expected}")
    ]
