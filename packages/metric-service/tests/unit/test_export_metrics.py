# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unified exports preserve delivery."""

from __future__ import annotations

from typing import Any

import pytest
from coa_common.response import api_response
from coa_metrics import metric_grant
from coa_metrics.api import export_osi, metric_api_handler

from .test_import_metrics import NS, reply

pytestmark = pytest.mark.unit


def event(query: dict[str, Any]) -> dict[str, Any]:
    return {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/export-metrics",
        "pathParameters": {"namespaceId": NS},
        "queryStringParameters": query,
        "multiValueQueryStringParameters": {"names": ["a", "b"]},
        "requestContext": {"authorizer": {"principalId": "caller", "email": "caller"}},
    }


@pytest.fixture(autouse=True)
def isolate_missing_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metric_api_handler, "_crud_route", lambda *args: lambda *args: api_response(418, {}))


def test_unified_osi_keeps_multi_value_names_and_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    legacy_body = {"downloadUrl": "https://test.example.com/file", "expiresIn": 60}

    def legacy(request: dict[str, Any], context: Any) -> dict[str, Any]:
        calls.append(request)
        return api_response(200, legacy_body)

    monkeypatch.setattr(export_osi, "handler", legacy)
    monkeypatch.setattr(metric_api_handler, "export_osi_handler", legacy)
    assert reply(metric_api_handler.handler(event({"documentFormat": "osi", "format": "s3"}), None)) == (
        200,
        {"documentFormat": "osi", **legacy_body},
    )
    assert len(calls) == 1
    assert calls[0]["queryStringParameters"] == {"format": "s3"}
    assert calls[0]["multiValueQueryStringParameters"]["names"] == ["a", "b"]


def test_legacy_osi_route_is_export_osi(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = api_response(200, {"content": "version: 1.0"})
    monkeypatch.setattr(metric_api_handler, "export_osi_handler", lambda *args: expected)
    request = event({})
    request["resource"] = "/namespaces/{namespaceId}/export-osi"
    assert metric_api_handler.handler(request, None) == expected


def test_missing_namespace_refuses_before_grant_or_export(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a missing namespace must be refused before grant or catalog access")

    monkeypatch.setattr(metric_grant, "for_caller", forbidden)
    request = event({"documentFormat": "coa-native"})
    request["pathParameters"] = None
    assert reply(metric_api_handler.handler(request, None)) == (400, {"message": "namespaceId is required"})
