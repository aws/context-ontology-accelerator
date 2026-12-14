# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The deployed metric Lambda serves GET .../evaluate-metrics/catalog, as the local API does.

The Evaluate page reads its entities, segments and metrics from this route; before it existed the deployed handler sent
it to ListMetrics. The local API and the deployed handler share one implementation, so their bodies are equal.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.get_evaluate_catalog_response_content import (  # type: ignore[import-untyped]
    GetEvaluateCatalogResponseContent,
)
from coa_metrics.api import evaluate_metrics, metric_api_handler

from .local_api_script import local_api
from .test_evaluate_metrics_handler import PG_ITEM, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_segment_discovery import _governed

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

CATALOG_ROUTE = "/namespaces/{namespaceId}/evaluate-metrics/catalog"


def _get(namespace: str) -> tuple[int, Any]:
    event = {"httpMethod": "GET", "resource": CATALOG_ROUTE, "pathParameters": {"namespaceId": namespace}}
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})):
        response = metric_api_handler.handler(event, None)
    return response["statusCode"], json.loads(response["body"])


def test_the_deployed_handler_serves_the_evaluate_catalog() -> None:
    ids = _governed()
    status, body = _get("N1")
    assert status == 200, body
    assert set(body) == {"entities", "datasets", "relationships", "segments", "metrics"}
    [entity] = body["entities"]
    assert {k: entity[k] for k in ("entityId", "name", "dimensions")} == {
        "entityId": entity["entityId"],
        "name": "customer",
        "dimensions": [],
    }
    assert entity["identity"]["kind"] == "SQL_KEY"  # serve's Tier 1 matcher decodes the entity from its identity
    assert sorted(s["segmentId"] for s in body["segments"]) == sorted(ids.values())
    assert [m["name"] for m in body["metrics"]] == ["revenue"]


def test_the_deployed_catalog_equals_the_local_api_discovery() -> None:
    _governed()
    status, body = _get("N1")
    assert status == 200
    assert body == local_api.discovery("N1")


def test_the_catalog_of_an_unknown_namespace_is_a_404() -> None:
    _governed()
    status, body = _get("N2")
    assert (status, body) == (404, {"message": "namespace 'N2' was not found"})


def test_the_catalog_body_is_the_smithy_output() -> None:
    _governed()
    status, body = _get("N1")
    assert status == 200
    GetEvaluateCatalogResponseContent.model_validate(body)
