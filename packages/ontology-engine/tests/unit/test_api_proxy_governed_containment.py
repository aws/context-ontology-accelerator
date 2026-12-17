# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ontology proxy marks the namespace-wide graph reads of a caller whose grant declares allowedMetrics.

Containment: on the graph search, vertex, schema and embedding reads the proxy reads the
caller's grant with the shared rule (``coa_common``, as metric reads do). For a caller whose grant on the namespace
declares ``allowedMetrics`` it sends ``X-Coa-Governed-Metrics: hidden`` to the ECS service, which then leaves the
governed-metrics graph out. The proxy builds the backend headers itself, so a client's copy of the mark, in any
casing, never reaches the service. A failed or malformed grant read is a 503 and nothing is forwarded.

Identity: both API Gateway events and direct invokes without a caller identity are 403. MCP and data-layer
forwarders propagate the caller's context. Callers without allowedMetrics and every other route are forwarded
unmarked and unchanged.
"""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common import metric_grant_read
from coa_common.response import security_headers
from coa_mcp.clients.lambda_client import LambdaClient
from coa_mcp.tools import discovery

pytestmark = pytest.mark.unit

NS = "3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e"
MARK = "X-coa-governed-metrics"  # as urllib stores a header name
IDENTITY = {"principalId": "ana@example.com", "userId": "ana@example.com", "sub": "sub-ana", "email": "ana@example.com"}
RESTRICTED = {"resourceId": NS, "role": "data-analyst", "allowedMetrics": ["revenue"]}
UNRESTRICTED = {"resourceId": NS, "role": "data-analyst"}

_STUDIO = "/namespaces/{namespaceId}/proposals/{proposalId}/studio"
CONTAINED: dict[str, tuple[str, str, dict[str, str] | None, dict[str, str], str | None]] = {
    # name: (method, resource, query, path params beyond namespaceId, body)
    "graph-search": ("GET", "/namespaces/{namespaceId}/graph/search", {"q": "revenue"}, {}, None),
    "graph-class": ("GET", "/namespaces/{namespaceId}/graph/class", {"uri": "urn:coa:x:metric:revenue"}, {}, None),
    "graph-object-property": (
        "GET",
        "/namespaces/{namespaceId}/graph/object-property",
        {"uri": "urn:coa:vocab#governedMetricFor"},
        {},
        None,
    ),
    "graph-datatype-property": (
        "GET",
        "/namespaces/{namespaceId}/graph/datatype-property",
        {"uri": "https://example.org/shop#revenue_band"},
        {},
        None,
    ),
    "schema": ("GET", "/namespaces/{namespaceId}/schema", {"maxResults": "500"}, {}, None),
    "graph-schema": ("GET", "/namespaces/{namespaceId}/graph/schema", None, {}, None),
    "embeddings-search": (
        "POST",
        "/namespaces/{namespaceId}/embeddings/search",
        None,
        {},
        json.dumps({"vector": [1.0], "embedding_type": "lexical", "model_id": "m", "entity_type": "metric"}),
    ),
    "embeddings-by-entity": (
        "GET",
        "/namespaces/{namespaceId}/embeddings/by-entity/{entityUri}",
        None,
        {"entityUri": "urn%3Acoa%3Ax%3Ametric%3Arevenue"},
        None,
    ),
    # The routes that list the governed metrics a version or a designer draft would break.
    "version": ("GET", "/namespaces/{namespaceId}/ontology/versions/{version}", None, {"version": "3"}, None),
    "version-deploy": (
        "POST",
        "/namespaces/{namespaceId}/ontology/versions/{version}/deploy",
        None,
        {"version": "3"},
        json.dumps({"acknowledgedBreakingMetrics": []}),
    ),
    "proposal": ("GET", "/namespaces/{namespaceId}/proposals/{proposalId}", None, {"proposalId": "p-1"}, None),
    "studio-accept-preview": (
        "GET",
        "/namespaces/{namespaceId}/proposals/{proposalId}/studio/accept-preview",
        None,
        {"proposalId": "p-1"},
        None,
    ),
    "studio-checks": (
        "GET",
        "/namespaces/{namespaceId}/proposals/{proposalId}/studio/checks",
        None,
        {"proposalId": "p-1"},
        None,
    ),
    # The designer assistant's turns: their checks list the governed metrics the draft would break.
    "studio-message": (
        "POST",
        "/namespaces/{namespaceId}/proposals/{proposalId}/studio/messages",
        None,
        {"proposalId": "p-1"},
        json.dumps({"text": "Check the draft", "selection": []}),
    ),
    "studio-question-check": (
        "POST",
        "/namespaces/{namespaceId}/proposals/{proposalId}/studio/questions/{questionId}/check",
        None,
        {"proposalId": "p-1", "questionId": "q-1"},
        None,
    ),
    "studio-question-suggestions": (
        "POST",
        "/namespaces/{namespaceId}/proposals/{proposalId}/studio/question-suggestions",
        None,
        {"proposalId": "p-1"},
        None,
    ),
    # What the assistant's turns wrote, which may name the metrics, and the deploys the metrics held.
    "studio-events": ("GET", f"{_STUDIO}/events", None, {"proposalId": "p-1"}, None),
    "studio-change-sets": ("GET", f"{_STUDIO}/changesets", None, {"proposalId": "p-1"}, None),
    "studio-change-set-apply": (
        "POST",
        f"{_STUDIO}/changesets/{{changeSetId}}/apply",
        None,
        {"proposalId": "p-1", "changeSetId": "cs-1"},
        json.dumps({"expectedRevision": 0}),
    ),
    "studio-change-set-discard": (
        "POST",
        f"{_STUDIO}/changesets/{{changeSetId}}/discard",
        None,
        {"proposalId": "p-1", "changeSetId": "cs-1"},
        None,
    ),
    "studio-history": ("GET", f"{_STUDIO}/history", None, {"proposalId": "p-1"}, None),
    "studio-questions": ("GET", "/namespaces/{namespaceId}/studio/questions", None, {}, None),
    "studio-question-put": (
        "PUT",
        "/namespaces/{namespaceId}/studio/questions/{questionId}",
        None,
        {"questionId": "q-1"},
        json.dumps({"text": "Which orders ship today?"}),
    ),
    "proposals": ("GET", "/namespaces/{namespaceId}/proposals", {"status": "accepted"}, {}, None),
}
NOT_CONTAINED = {
    "ontologies": ("GET", "/namespaces/{namespaceId}/ontologies", None, {}, None),
    "ontology-overview": (
        "GET",
        "/namespaces/{namespaceId}/graph/ontology-overview",
        {"ontology_id": "https://example.org/shop#"},
        {},
        None,
    ),
}
_Q = f"namespace={NS}"
FORWARDED = {  # name: (method, path and query, body) as the ECS service receives them from an unrestricted caller
    "embeddings-by-entity": ("GET", f"/embeddings/by-entity/urn:coa:x:metric:revenue?{_Q}", None),
    "embeddings-search": ("POST", f"/embeddings/search?{_Q}", CONTAINED["embeddings-search"][4].encode()),
    "graph-class": ("GET", f"/graph/class/?uri=urn%3Acoa%3Ax%3Ametric%3Arevenue&{_Q}", None),
    "graph-datatype-property": (
        "GET",
        f"/graph/datatype-property/?uri=https%3A%2F%2Fexample.org%2Fshop%23revenue_band&{_Q}",
        None,
    ),
    "graph-object-property": ("GET", f"/graph/object-property/?uri=urn%3Acoa%3Avocab%23governedMetricFor&{_Q}", None),
    "graph-schema": ("GET", f"/graph/schema?{_Q}", None),
    "graph-search": ("GET", f"/graph/search?q=revenue&{_Q}", None),
    "ontologies": ("GET", f"/ontologies/?{_Q}", None),
    "ontology-overview": (
        "GET",
        f"/graph/ontology-overview?ontology_id=https%3A%2F%2Fexample.org%2Fshop%23&{_Q}",
        None,
    ),
    "schema": ("GET", f"/graph/schema?max_results=500&{_Q}", None),
    "version": ("GET", f"/ontology/versions/3?{_Q}", None),
    "version-deploy": ("POST", f"/ontology/versions/3/deploy?{_Q}", CONTAINED["version-deploy"][4].encode()),
    "proposal": ("GET", f"/ontology/proposals/p-1?{_Q}", None),
    "studio-accept-preview": ("GET", f"/ontology/proposals/p-1/studio/accept-preview?{_Q}", None),
    "studio-checks": ("GET", f"/ontology/proposals/p-1/studio/checks?{_Q}", None),
    "studio-message": (
        "POST",
        f"/ontology/proposals/p-1/studio/messages?{_Q}",
        CONTAINED["studio-message"][4].encode(),
    ),
    "studio-question-check": ("POST", f"/ontology/proposals/p-1/studio/questions/q-1/check?{_Q}", None),
    "studio-question-suggestions": ("POST", f"/ontology/proposals/p-1/studio/question-suggestions?{_Q}", None),
    "studio-events": ("GET", f"/ontology/proposals/p-1/studio/events?{_Q}", None),
    "studio-change-sets": ("GET", f"/ontology/proposals/p-1/studio/changesets?{_Q}", None),
    "studio-change-set-apply": (
        "POST",
        f"/ontology/proposals/p-1/studio/changesets/cs-1/apply?{_Q}",
        CONTAINED["studio-change-set-apply"][4].encode(),
    ),
    "studio-change-set-discard": ("POST", f"/ontology/proposals/p-1/studio/changesets/cs-1/discard?{_Q}", None),
    "studio-history": ("GET", f"/ontology/proposals/p-1/studio/history?{_Q}", None),
    "studio-questions": ("GET", f"/ontology/studio/questions?{_Q}", None),
    "studio-question-put": (
        "PUT",
        f"/ontology/studio/questions/q-1?{_Q}",
        CONTAINED["studio-question-put"][4].encode(),
    ),
    "proposals": ("GET", f"/ontology/proposals/?status=accepted&{_Q}", None),
}
_OK = {
    "statusCode": 200,
    # The proxy writes the security headers on every answer it forwards.
    "headers": {
        "Access-Control-Allow-Origin": "https://app.example.com",
        "Access-Control-Expose-Headers": "x-amzn-ErrorType",
        "Content-Type": "application/json",
        **security_headers(),
    },
    "body": '{"ok": true}',
}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "http://ontology-engine.ns:8001")
    monkeypatch.setenv("ALLOWED_ORIGIN", "https://app.example.com")  # as test_api_proxy_handler: read at import
    monkeypatch.setenv("RRM_TABLE_NAME", "rrm-test")
    monkeypatch.delenv("METRIC_GRANT_MODE", raising=False)


@pytest.fixture()
def grants(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[Any]]:
    """Answer every grant read with these items, or raise ``error``; returns the reads."""

    def install(*items: dict[str, Any], error: Exception | None = None) -> list[Any]:
        reads: list[Any] = []

        def query_all(params: Any) -> list[dict[str, Any]]:
            reads.append(params)
            if error is not None:
                raise error
            return [dict(item) for item in items]

        monkeypatch.setattr(metric_grant_read, "_dao", lambda table: SimpleNamespace(query_all=query_all))
        return reads

    return install


def _event(
    name: str,
    *,
    authorizer: dict[str, Any] | None = IDENTITY,
    request_context: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    method, resource, query, extra_path, body = {**CONTAINED, **NOT_CONTAINED}[name]
    context = request_context if request_context is not None else {"apiId": "a1b2c3", "stage": "prod"}
    if authorizer is not None and request_context is None:
        context = {**context, "authorizer": authorizer}
    return {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": NS, **extra_path},
        "queryStringParameters": dict(query) if query else None,
        "headers": headers if headers is not None else {"Content-Type": "application/json"},
        "body": body,
        "isBase64Encoded": False,
        "requestContext": context,
    }


def _send(event: dict[str, Any]) -> tuple[dict[str, Any], MagicMock]:
    from coa_ontology import api_proxy_handler  # reads ONTOLOGY_ENGINE_ENDPOINT at import, so after _env sets it

    response = MagicMock(status=200)
    response.read.return_value = b'{"ok": true}'
    response.__enter__ = MagicMock(return_value=response)
    response.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=response) as urlopen:
        return api_proxy_handler.handler(event, None), urlopen


def _forwarded(urlopen: MagicMock) -> Any:
    (request,), _ = urlopen.call_args
    return request


@pytest.mark.parametrize("name", sorted(CONTAINED))
def test_a_restricted_caller_s_read_is_marked(name: str, grants: Any) -> None:
    grants(RESTRICTED)
    result, urlopen = _send(_event(name))
    assert result["statusCode"] == 200
    assert _forwarded(urlopen).get_header(MARK) == "hidden"


@pytest.mark.parametrize("casing", ["X-Coa-Governed-Metrics", "x-coa-governed-metrics", "X-COA-GOVERNED-METRICS"])
@pytest.mark.parametrize("value", ["hidden", "visible", ""])
@pytest.mark.parametrize("grant", ["restricted", "unrestricted"])
def test_a_client_s_copy_of_the_mark_never_reaches_the_service(
    casing: str, value: str, grant: str, grants: Any
) -> None:
    headers = {"Content-Type": "application/json", casing: value}
    grants(RESTRICTED if grant == "restricted" else UNRESTRICTED)
    event = _event("graph-search", headers=headers)
    event["multiValueHeaders"] = {casing: [value, "visible"]}
    _, urlopen = _send(event)
    sent = [v for k, v in _forwarded(urlopen).header_items() if k.lower() == MARK.lower()]
    assert sent == (["hidden"] if grant == "restricted" else [])


@pytest.mark.parametrize("name", sorted(CONTAINED))
@pytest.mark.parametrize(
    "failure",
    ["read-fails", "allowed-metrics-is-a-string", "allowed-metrics-is-a-set", "table-unconfigured"],
)
def test_a_failed_or_malformed_grant_read_is_503_and_forwards_nothing(
    name: str, failure: str, monkeypatch: pytest.MonkeyPatch, grants: Any
) -> None:
    if failure == "table-unconfigured":
        monkeypatch.delenv("RRM_TABLE_NAME")
    item = {
        "allowed-metrics-is-a-string": {**RESTRICTED, "allowedMetrics": "revenue"},
        "allowed-metrics-is-a-set": {**RESTRICTED, "allowedMetrics": {"revenue"}},
    }.get(failure, RESTRICTED)
    error = RuntimeError("DynamoDB unavailable") if failure == "read-fails" else None
    grants(item, error=error)
    result, urlopen = _send(_event(name))
    assert result["statusCode"] == 503, result
    urlopen.assert_not_called()


@pytest.mark.parametrize("name", ["studio-message", "studio-question-check"])
def test_a_designer_turn_waits_on_the_grant_for_every_caller(name: str, grants: Any) -> None:
    """Only the grant says whether a turn hides the governed metrics, so a designer message or question check reads
    it for every caller, as the Checks tab does: a caller whose grant declares no allowedMetrics gets a 503 when the
    grant cannot be read and a 403 without a caller identity, and no turn starts."""
    grants(UNRESTRICTED, error=RuntimeError("DynamoDB unavailable"))
    unreadable, unreadable_urlopen = _send(_event(name))
    grants(UNRESTRICTED)
    anonymous, anonymous_urlopen = _send(_event(name, authorizer=None))
    assert (unreadable["statusCode"], anonymous["statusCode"]) == (503, 403)
    unreadable_urlopen.assert_not_called()
    anonymous_urlopen.assert_not_called()


@pytest.mark.parametrize(
    "request_context",
    [
        {"apiId": "a1b2c3", "stage": "prod"},
        {"apiId": "a1b2c3", "stage": "prod", "authorizer": {}},
        {"apiId": "a1b2c3", "stage": "prod", "authorizer": {"principalId": "", "groups": "analysts"}},
        {"apiId": "a1b2c3", "stage": "data-layer"},
    ],
    ids=["no-authorizer", "empty-authorizer", "no-user-in-authorizer", "api-gateway-shaped-stage-data-layer"],
)
def test_an_api_gateway_event_without_a_caller_is_403(request_context: dict[str, Any], grants: Any) -> None:
    grants(UNRESTRICTED)
    result, urlopen = _send(_event("schema", request_context=request_context))
    assert result["statusCode"] == 403, result
    urlopen.assert_not_called()


@pytest.mark.parametrize("name", sorted(CONTAINED))
def test_a_direct_invoke_without_identity_is_refused(name: str, grants: Any) -> None:
    """Local MCP and internal forwarding require a caller on every metric-bearing read."""
    grants(RESTRICTED)
    result, urlopen = _send(_event(name, request_context={"stage": "data-layer"}))
    assert result["statusCode"] == 403
    urlopen.assert_not_called()


def test_a_direct_invoke_with_identity_reads_the_grant(grants: Any) -> None:
    """MCP's describe_schema and the data layer pass the caller's authorizer context: the shared rule applies."""
    grants(RESTRICTED)
    _, urlopen = _send(_event("schema", request_context={"stage": "mcp", "authorizer": IDENTITY}))
    assert _forwarded(urlopen).get_header(MARK) == "hidden"


@pytest.mark.parametrize("name", sorted(NOT_CONTAINED))
def test_other_routes_read_no_grant_and_are_never_marked(name: str, grants: Any) -> None:
    reads = grants(RESTRICTED)
    _, urlopen = _send(_event(name))
    assert reads == []
    assert _forwarded(urlopen).get_header(MARK) is None


@pytest.mark.parametrize("name", sorted({**CONTAINED, **NOT_CONTAINED}))
@pytest.mark.parametrize("grant", ["no-grant-item", "grant-without-allowed-metrics"])
def test_a_caller_without_allowed_metrics_is_forwarded_unmarked_and_unchanged(
    grant: str, name: str, grants: Any
) -> None:
    grants(*(() if grant == "no-grant-item" else (UNRESTRICTED,)))
    result, urlopen = _send(_event(name))
    request = _forwarded(urlopen)
    method, path_and_query, data = FORWARDED[name]
    assert [result, (request.get_method(), request.selector, request.header_items(), request.data)] == [
        _OK,
        # The caller is forwarded as X-Coa-Principal (studio authorship), never a governed mark.
        (method, path_and_query, [("Content-type", "application/json"), ("X-coa-principal", "ana@example.com")], data),
    ]


def test_mcp_describe_schema_for_a_restricted_caller_is_marked(grants: Any) -> None:
    """MCP's own describe_schema, through its own synthetic event, reaches the proxy with the caller's identity."""
    sent: list[Any] = []

    def invoke(**request: Any) -> dict[str, Any]:
        assert request["InvocationType"] == "RequestResponse"
        result, urlopen = _send(json.loads(request["Payload"]))
        sent.append(_forwarded(urlopen))
        result["body"] = json.dumps({"classes": []})
        return {"Payload": io.BytesIO(json.dumps(result).encode())}

    sdk = MagicMock(invoke=invoke)
    with patch("coa_mcp.clients.lambda_client.boto3.client", side_effect=[sdk, MagicMock()]):
        client = LambdaClient("us-east-1")
    grants(RESTRICTED)
    asyncio.run(discovery.describe_schema(client, NS, "token", authorizer_context=IDENTITY))
    (request,) = sent
    assert request.get_header(MARK) == "hidden"
