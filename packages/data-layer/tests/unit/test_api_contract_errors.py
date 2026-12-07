# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A RunSparqlQuery that runs out of time answers the 504 error shape the Smithy model publishes.

Serve answers a console query that passes its 20 second budget with a 504, and the data layer
answers its own 504 when it stops waiting after its 29 second REST budget. Without a 504 error on
the operation, a generated client cannot map either to a modeled error. Source of truth is the
generated OpenAPI (``smithy-generated/openapi/openapi/DataLayerService.openapi.json``), as in
``test_api_contract_conformance.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import URLError

import pytest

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

pytestmark = pytest.mark.unit

_OPENAPI = (
    Path(__file__).resolve().parents[4] / "smithy-generated" / "openapi" / "openapi" / "DataLayerService.openapi.json"
)
_EVENT = {
    "httpMethod": "POST",
    "resource": "/namespaces/{namespaceId}/sparql",
    "pathParameters": {"namespaceId": "22222222-2222-4222-8222-222222222222"},
    "body": json.dumps({"sparql": "SELECT ?p WHERE { ?p a <http://e/o#Patient> }"}),
    "headers": {"Authorization": "Bearer test-token"},
    "requestContext": {
        "authorizer": {"principalId": "user@example.com", "email": "user@example.com", "groups": "", "globalRoles": ""}
    },
}


def _timeout_schema() -> dict[str, Any]:
    """The schema the model gives RunSparqlQuery's 504 response."""
    if not _OPENAPI.is_file():
        pytest.skip(
            f"{_OPENAPI} not found; it is generated, not committed. Run `make generate` "
            "to produce it (CI generates it before the unit-test jobs)."
        )
    spec = json.loads(_OPENAPI.read_text())
    op = spec["paths"]["/namespaces/{namespaceId}/sparql"]["post"]
    assert "504" in op["responses"], "RunSparqlQuery lists no 504 error"
    ref = op["responses"]["504"]["content"]["application/json"]["schema"]["$ref"]
    return spec["components"]["schemas"][ref.rsplit("/", 1)[1]]


@pytest.mark.parametrize(
    "upstream",
    [
        pytest.param(
            {"return_value": {"statusCode": 504, "message": "The query did not finish within 20 seconds"}},
            id="serve-budget",
        ),
        pytest.param({"side_effect": URLError(TimeoutError("timed out"))}, id="rest-budget"),
    ],
)
def test_a_sparql_query_out_of_time_is_the_modelled_504(upstream):
    with patch.object(handler_module, "_invoke_context_manager", **upstream):
        result = handler_module.handler(_EVENT, None)
    assert result["statusCode"] == 504
    body = json.loads(result["body"])
    schema = _timeout_schema()
    assert set(schema["required"]) <= set(body)
    assert set(body) - set(schema["properties"]) == set()
