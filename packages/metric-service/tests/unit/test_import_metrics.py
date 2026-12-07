# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unified imports preserve the existing OSI execution path."""

from __future__ import annotations

import json
from typing import Any

import pytest
from coa_common.response import api_response
from coa_control_plane_server.models.import_metrics_response_content import (  # type: ignore[import-untyped]
    ImportMetricsResponseContent,
)
from coa_metrics import metric_grant
from coa_metrics.api import import_osi, metric_api_handler

pytestmark = pytest.mark.unit
NS = "11111111-1111-1111-1111-111111111111"


def event(body: Any) -> dict[str, Any]:
    return {
        "httpMethod": "POST",
        "resource": "/namespaces/{namespaceId}/import-metrics",
        "pathParameters": {"namespaceId": NS},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "caller", "email": "caller"}},
    }


def reply(response: dict[str, Any]) -> tuple[int, Any]:
    return response["statusCode"], json.loads(response["body"])


@pytest.fixture(autouse=True)
def isolate_missing_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing action route must fail without accidentally executing CreateMetric."""
    monkeypatch.setattr(metric_api_handler, "_crud_route", lambda *args: lambda *args: api_response(418, {}))


@pytest.mark.parametrize("status", (200, 202))
def test_unified_osi_preserves_legacy_execution_response_and_controls(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    legacy_body = {"datasetsResolved": 2, "metricsCreated": 3, "metricsUpdated": 4, "warnings": ["kept"]}
    if status == 202:
        legacy_body |= {"jobId": "job", "status": "IN_PROGRESS"}
    calls: list[dict[str, Any]] = []

    def legacy(request: dict[str, Any], context: Any) -> dict[str, Any]:
        calls.append(request)
        return api_response(status, legacy_body, {"X-Legacy": "kept"})

    monkeypatch.setattr(import_osi, "handler", legacy)
    monkeypatch.setattr(metric_api_handler, "import_osi_handler", legacy)
    body = {"documentFormat": "osi", "content": "version: 1.0", "dryRun": False, "clientToken": "retry"}
    response = metric_api_handler.handler(event(body), None)
    assert reply(response) == (status, {"documentFormat": "osi", "result": {"osi": legacy_body}})
    parsed = ImportMetricsResponseContent.from_dict(reply(response)[1])
    assert parsed is not None and parsed.result.actual_instance is not None
    assert response["headers"]["X-Legacy"] == "kept"
    assert len(calls) == 1
    assert json.loads(calls[0]["body"]) == {"content": "version: 1.0", "clientToken": "retry"}


def test_unified_osi_dry_run_refuses_before_legacy_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("OSI dryRun must not read S3, reconcile metadata, enqueue or execute")

    monkeypatch.setattr(import_osi, "handler", forbidden)
    monkeypatch.setattr(metric_api_handler, "import_osi_handler", forbidden)
    response = metric_api_handler.handler(event({"documentFormat": "osi", "s3Key": "file", "dryRun": True}), None)
    status, body = reply(response)
    assert status == 400
    assert body["code"] == "unsupported_feature"


def test_unified_osi_error_passes_through(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = api_response(409, {"message": "token conflict"}, {"X-Legacy": "kept"})
    monkeypatch.setattr(import_osi, "handler", lambda *args: expected)
    monkeypatch.setattr(metric_api_handler, "import_osi_handler", lambda *args: expected)
    named = {**expected, "headers": {**expected["headers"], "X-Amzn-ErrorType": "ConflictError"}}
    assert metric_api_handler.handler(event({"documentFormat": "osi", "content": "version: 1.0"}), None) == named


@pytest.mark.parametrize(
    "body",
    [
        {"content": "anything"},
        {"documentFormat": "unknown", "content": "anything"},
        {"documentFormat": "osi", "content": "anything", "s3Key": "file"},
        {"documentFormat": "osi", "content": "anything", "replace": False},
        {"documentFormat": "metric-records", "content": "anything", "acceptLosses": False},
        {"documentFormat": "coa-native", "content": "anything", "clientToken": "token"},
    ],
)
def test_enabled_import_refuses_ambiguous_or_unsupported_controls_before_grant(
    monkeypatch: pytest.MonkeyPatch, body: Any
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("invalid controls must be refused before the shared grant policy")

    monkeypatch.setattr(metric_grant, "for_caller", forbidden)
    assert reply(metric_api_handler.handler(event(body), None))[0] == 400
