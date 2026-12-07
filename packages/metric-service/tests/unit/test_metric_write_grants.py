# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Write authority is independent of whether a forbidden name exists."""

from __future__ import annotations

import base64
import json
from typing import Any
from unittest.mock import Mock

import pytest
from coa_common import metric_grant_read
from coa_metrics import metric_grant
from coa_metrics.api import create_metric, update_metric, validate_metric

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants, pytest.mark.usefixtures("no_data_grant")]


NS = "11111111-1111-4111-8111-111111111111"


@pytest.mark.parametrize("module", [create_metric, update_metric, validate_metric])
@pytest.mark.parametrize("allowed", [[], ["revenue"]])
@pytest.mark.parametrize("encoded", [False, True])
def test_ungranted_write_target_is_uniform_403_before_any_existence_check(
    module: Any, allowed: list[str], encoded: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset(allowed))
    if hasattr(module, "_enforce_source"):
        monkeypatch.setattr(module, "_enforce_source", lambda *_: (None, None))
    if hasattr(module, "_validate_soft"):
        monkeypatch.setattr(module, "_validate_soft", lambda *_args, **_kwargs: [])
    store = Mock()
    if hasattr(module, "_get_neptune"):
        monkeypatch.setattr(module, "_get_neptune", store)
    writer = Mock()
    if hasattr(module, "_writer"):
        monkeypatch.setattr(module, "_writer", writer)
    body = {
        "name": "cost",
        "description": "Caller definition",
        "dataSourceId": "ds",
        "sourceTable": "orders",
        "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT SUM(total) FROM orders"}]},
    }
    if module is update_metric:
        body.pop("name")
    event = {
        "pathParameters": {"namespaceId": NS, "name": "cost"},
        "requestContext": {"authorizer": {"sub": "caller"}},
        "body": json.dumps(body),
        "isBase64Encoded": encoded,
    }
    if encoded:
        event["body"] = base64.b64encode(event["body"].encode()).decode()
    responses = []
    for existing in (None, {"name": "cost", "description": "Private definition"}):
        store.return_value.get_metric.return_value = existing
        response = module.handler(event, None)
        responses.append(response)
    assert responses[0] == responses[1]
    assert responses[0]["statusCode"] == 403, responses[0]
    assert json.loads(responses[0]["body"]) == {"message": "Access denied"}
    store.assert_not_called()
    writer.assert_not_called()


@pytest.mark.parametrize("raw", ["!!!!", "null", "[]", "{"])
def test_unreadable_body_is_left_for_handler_validation(raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metric_grant_read, "allowed_metrics", lambda *_: frozenset())
    event = {
        "pathParameters": {"namespaceId": NS},
        "requestContext": {"authorizer": {"sub": "caller"}},
        "body": raw if raw == "!!!!" else base64.b64encode(raw.encode()).decode(),
        "isBase64Encoded": True,
    }
    seen = []

    @metric_grant.guarded("CreateMetric")
    def invalid_input(request: dict, context: Any) -> dict:
        seen.append(request["body"])
        return {"statusCode": 400, "body": '{"message":"Invalid request"}'}

    assert invalid_input(event, None)["statusCode"] == 400
    assert seen == [event["body"]]
