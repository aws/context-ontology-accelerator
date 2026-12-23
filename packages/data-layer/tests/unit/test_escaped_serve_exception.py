# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An exception that escaped serve's entrypoint is a 500 on every route, with none of its text.

bedrock-agentcore answers such an exception with its own event, which has no ``statusCode``: a route that took a
missing status as 200 returned the event, the exception's text included (a role or memory ARN), as an answer.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# The handler module reads env vars at import time.
with patch.dict(
    "os.environ",
    {
        "AGENTCORE_RUNTIME_ARN": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/test",
        "AWS_REGION": "us-east-1",
        "ALLOWED_ORIGIN": "https://app.example.com",
        "ONTOLOGY_PROXY_LAMBDA_ARN": "arn:aws:lambda:us-east-1:123456789012:function:test-ontology-proxy",
    },
):
    from coa_data_layer import handler as handler_module
    from coa_data_layer.handler import handler

pytestmark = pytest.mark.unit

_ARN = "arn:aws:bedrock-agentcore:us-east-1:123456789012:memory/m-secret"
_ESCAPED = {
    "error": f"An error occurred (AccessDeniedException) when calling GetEvent: {_ARN}",
    "error_type": "ClientError",
    "message": "An error occurred during streaming",
}
_ROUTES = {
    "query": ("/namespaces/{namespaceId}/query", {"query": "hi"}),
    "translate": ("/namespaces/{namespaceId}/translate", {"query": "hi"}),
    "sparql": ("/namespaces/{namespaceId}/sparql", {"sparql": "SELECT * WHERE { ?s ?p ?o }"}),
    "kbSearch": ("/namespaces/{namespaceId}/kb/search", {"query": "hi"}),
    "graphTraverse": ("/namespaces/{namespaceId}/graph/traverse", {"startUri": "https://example.com/onto#A"}),
}


def _event(resource: str, body: dict) -> dict:
    return {
        "httpMethod": "POST",
        "resource": resource,
        "pathParameters": {"namespaceId": "22222222-2222-4222-8222-222222222222"},
        "body": json.dumps(body),
        "headers": {"Authorization": "Bearer test-token"},
        "requestContext": {"authorizer": {"principalId": "user@example.com", "email": "user@example.com"}},
    }


def _urlopen_answering(answer: dict, *, sse: bool) -> MagicMock:
    raw = (f"data: {json.dumps(answer)}\n\n" if sse else json.dumps(answer)).encode("utf-8")
    chunks = [b"", raw]

    def read(*_args):
        return chunks.pop() if chunks else b""

    cm = MagicMock()
    cm.__enter__.return_value.read.side_effect = cm.__enter__.return_value.read1.side_effect = read
    cm.__exit__.return_value = False
    return MagicMock(return_value=cm)


@pytest.mark.parametrize("sse", [True, False], ids=["sse", "plain-json"])
@pytest.mark.parametrize("route", sorted(_ROUTES))
def test_an_exception_that_escaped_serve_is_a_500_without_its_text(route: str, sse: bool) -> None:
    resource, body = _ROUTES[route]
    with patch.object(handler_module.urllib_request, "urlopen", _urlopen_answering(_ESCAPED, sse=sse)):
        response = handler(_event(resource, body), SimpleNamespace(get_remaining_time_in_millis=lambda: 121_000))
    assert response["statusCode"] == 500, response
    assert json.loads(response["body"])["message"] == "Context Manager failed while answering"
    assert "m-secret" not in response["body"] and "AccessDenied" not in response["body"]


@pytest.mark.parametrize(
    "answer",
    [
        {"result": {"answer": "42"}, "requestId": "r-1"},
        {"sparqlQuery": "SELECT * WHERE { ?s ?p ?o }", "confidence": {"score": 0.9}},
        {"statusCode": 404, "error": "NoResultError", "message": "No result", "error_type": "NoResultError"},
    ],
    ids=["an-answer", "an-answer-with-no-result-member", "a-serve-error"],
)
def test_only_that_shape_is_taken_for_an_escaped_exception(answer: dict) -> None:
    assert not handler_module._escaped_exception(answer)
