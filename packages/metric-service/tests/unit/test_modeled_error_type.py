# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every metric error answer names its modelled shape in ``X-Amzn-ErrorType``, as the data layer does.

A Smithy restJson1 client picks an error's type from that header, else from the body's ``code``, else from
``__type``. ValidationError and ConflictError carry a reason in ``code`` (``schema_validation``, ``in_use``), so
without the header a generated client raises an error named after the reason, and ``instanceof ConflictError`` fails.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics.api import create_metric, update_metric

from . import golden_compat as gc
from . import h2_recorder as h2
from .interchange_fixtures import dispatch

pytestmark = pytest.mark.unit

RAW = {
    "dataSourceId": gc.SQL_SOURCE["sourceId"],
    "sourceTable": "orders",
    "description": "Every order",
    "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT COUNT(*) FROM orders"}]},
}


def rest_json1_error_type(response: dict[str, Any]) -> str | None:
    """The error type a restJson1 client resolves (smithy-typescript ``loadRestJsonErrorCode``)."""

    def sanitized(value: str) -> str:
        return value.split(":", 1)[0].split("#")[-1]

    headers = {k.lower(): v for k, v in (response.get("headers") or {}).items()}
    if "x-amzn-errortype" in headers:
        return sanitized(headers["x-amzn-errortype"])
    body = json.loads(response.get("body") or "null")
    if isinstance(body, dict):
        for member in ("code", "__type"):
            if isinstance(body.get(member), str):
                return sanitized(body[member])
    return None


@pytest.fixture
def world() -> Any:
    quiet = {"_get_opensearch": MagicMock(), "_get_eventbridge": MagicMock()}
    with (
        gc.local_store(),
        patch.object(gc._Sources, "items", h2.SOURCES),
        h2._caller(None),
        patch.multiple(create_metric, **quiet),
        patch.multiple(update_metric, **quiet),
    ):
        yield


def _send(method: str, resource: str, body: Any = None, name: str | None = None, query: Any = None) -> dict[str, Any]:
    return dispatch(
        {
            "httpMethod": method,
            "resource": resource,
            "pathParameters": {"namespaceId": h2.NS, **({"name": name} if name else {})},
            "queryStringParameters": query,
            "body": None if body is None else json.dumps(body),
            "requestContext": {"authorizer": {"principalId": gc.PRINCIPAL, "email": gc.PRINCIPAL}},
        }
    )


def _create(name: str) -> None:
    assert _send("POST", h2.METRICS, {**RAW, "name": name})["statusCode"] == 201


def test_a_schema_refusal_with_a_code_resolves_as_validation_error(world: None) -> None:
    refused = _send("POST", h2.METRICS, {k: v for k, v in RAW.items() if k != "expression"} | {"name": "bare"})
    assert refused["statusCode"] == 400
    assert json.loads(refused["body"])["code"] == "schema_validation"  # the reason stays a body member
    assert refused["headers"]["X-Amzn-ErrorType"] == "ValidationError"
    assert rest_json1_error_type(refused) == "ValidationError"
    without_header = {**refused, "headers": {k: v for k, v in refused["headers"].items() if k != "X-Amzn-ErrorType"}}
    assert rest_json1_error_type(without_header) == "schema_validation"  # what a client resolved before


def test_a_duplicate_create_resolves_as_conflict_error(world: None) -> None:
    _create("orders_total")
    refused = _send("POST", h2.METRICS, {**RAW, "name": "orders_total"})
    assert refused["statusCode"] == 409
    assert rest_json1_error_type(refused) == "ConflictError"


def test_a_missing_metric_resolves_as_not_found_error(world: None) -> None:
    missing = _send("GET", h2.METRIC, name="nowhere")
    assert missing["statusCode"] == 404
    assert rest_json1_error_type(missing) == "NotFoundError"


@pytest.mark.parametrize("resource", [h2.METRICS, h2.METRIC])
def test_an_unknown_view_resolves_as_validation_error(world: None, resource: str) -> None:
    _create("orders_total")
    refused = _send("GET", resource, name="orders_total" if resource == h2.METRIC else None, query={"view": "all"})
    assert refused["statusCode"] == 400
    assert rest_json1_error_type(refused) == "ValidationError"


def test_a_token_replayed_under_another_view_resolves_as_validation_error(world: None) -> None:
    _create("a_total")
    _create("b_total")
    first = _send("GET", h2.METRICS, query={"view": "models", "maxResults": "1"})
    token = json.loads(first["body"])["nextToken"]
    refused = _send("GET", h2.METRICS, query={"view": "metrics", "maxResults": "1", "nextToken": token})
    assert refused["statusCode"] == 400, refused
    assert rest_json1_error_type(refused) == "ValidationError"


def test_a_success_and_an_unmodelled_status_name_no_error_type(world: None) -> None:
    _create("orders_total")
    read = _send("GET", h2.METRIC, name="orders_total")
    assert read["statusCode"] == 200 and "X-Amzn-ErrorType" not in read["headers"]
    not_allowed = _send("PATCH", h2.METRIC, name="orders_total")
    assert not_allowed["statusCode"] == 405 and "X-Amzn-ErrorType" not in not_allowed["headers"]


def test_every_answer_lets_a_browser_read_the_error_type(world: None) -> None:
    missing = _send("GET", h2.METRIC, name="nowhere")
    assert "x-amzn-errortype" in missing["headers"]["Access-Control-Expose-Headers"].lower()
