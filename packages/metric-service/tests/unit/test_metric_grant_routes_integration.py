# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hermetic integration of the router, real grant merge and persisted SPARQL metric stores.

Only DynamoDB transport and external publication are stubbed. The local SPARQL engine persists real envelopes and
metric projections, so authorization is verified against the same identities the API reads with either switch state.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import Mock

import pytest
from coa_metrics.api import delete_metric, evaluate_metrics, export_osi, get_metric, list_metrics, metric_api_handler

from .governed_fixtures import _Sources
from .test_allowed_metrics import _grants
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401
from .test_governed_store import _catalog, _populate
from .test_governed_store import neptune as neptune  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants, pytest.mark.usefixtures("neptune")]


def _call(method: str, route: str, *, name: str = "", query: dict[str, str] | None = None) -> tuple[int, Any]:
    response = metric_api_handler.handler(
        {
            "httpMethod": method,
            "resource": route,
            "pathParameters": {"namespaceId": "N1", "name": name},
            "queryStringParameters": query,
            "requestContext": {"authorizer": {"sub": "caller", "globalRoles": "platform-admin"}},
        },
        None,
    )
    return response["statusCode"], json.loads(response["body"]) if response.get("body") else None


def test_id_grant_matches_default_model_list_export_and_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = _populate(_catalog())
    for module in (get_metric, list_metrics, export_osi, delete_metric):
        monkeypatch.setattr(module, "_neptune", None)
    monkeypatch.setattr(delete_metric, "_get_opensearch", Mock())
    monkeypatch.setattr(delete_metric, "_get_eventbridge", Mock())
    monkeypatch.setattr(
        evaluate_metrics,
        "_sources_registry",
        lambda: _Sources({"S1": {"sourceId": "S1", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}}),
    )
    grant = {"resourceId": "N1", "role": "data-steward", "allowedMetrics": [ids["legacy"]]}
    metric_route = "/namespaces/{namespaceId}/metrics/{name}"
    with _grants(grant):
        status, body = _call("GET", metric_route, name="legacy_revenue")
        assert status == 200 and body["metric"]["name"] == "legacy_revenue"
        status, body = _call("GET", metric_route, name="legacy_revenue", query={"view": "models"})
        assert status == 200
        assert body["model"]["name"] == "legacy_revenue"
        status, body = _call("GET", "/namespaces/{namespaceId}/metrics")
        assert status == 200 and [m["name"] for m in body["metrics"]] == ["legacy_revenue"]
        assert _call("GET", metric_route, name="revenue") == _call("GET", metric_route, name="missing")
        status, body = _call("GET", "/namespaces/{namespaceId}/export-osi")
        assert status == 200 and "legacy_revenue" in body["content"]
        assert body["withheld"] == 0
        assert _call("DELETE", metric_route, name="legacy_revenue")[0] == 204
        assert _call("GET", metric_route, name="legacy_revenue")[0] == 404


def test_empty_grant_hides_every_stored_metric_and_export_count(monkeypatch: pytest.MonkeyPatch) -> None:
    _populate(_catalog())
    for module in (get_metric, list_metrics, export_osi):
        monkeypatch.setattr(module, "_neptune", None)
    with _grants({"resourceId": "N1", "role": "data-steward", "allowedMetrics": []}):
        assert _call("GET", "/namespaces/{namespaceId}/metrics")[1] == {"metrics": [], "models": []}
        assert _call("GET", "/namespaces/{namespaceId}/metrics/{name}", name="legacy_revenue")[0] == 404
        status, body = _call("GET", "/namespaces/{namespaceId}/export-osi")
        assert status == 404
        assert "legacy_revenue" not in json.dumps(body) and "revenue" not in json.dumps(body)
