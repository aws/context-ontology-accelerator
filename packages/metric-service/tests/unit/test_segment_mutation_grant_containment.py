# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integrity refusals reveal dependency existence, but never dependent identities."""

import json
from unittest.mock import patch

import pytest
from coa_metrics.api import metric_api_handler

from .test_allowed_metrics import USER, _grants
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401
from .test_d1_deletes_clean_up import DELETED, KEPT, _Registry
from .test_d1_governed_delete_grants import METRIC, SEGMENT, _catalog, _segment_id
from .test_governed_import_grants import IMPORT, _post, _workspace
from .test_governed_store import neptune  # noqa: F401

IN_USE_MESSAGE = "Other objects depend on this one; remove those references first."

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune"), pytest.mark.real_metric_grants]


@pytest.mark.parametrize("dependent_kind", ["metric", "segment", "dataset", "entity", "relationship"])
def test_restricted_segment_delete_preserves_only_the_authorized_dependency_signal(dependent_kind: str) -> None:
    responses = []
    hidden_key = f"hidden_{dependent_kind}"
    for namespace, hidden in ((DELETED, False), (KEPT, True)):
        catalog = _workspace(namespace)
        segment = _segment_id(catalog, namespace, "real")
        if hidden and dependent_kind == "metric":
            catalog.create_metric(
                namespace,
                {
                    "name": "secretRevenue",
                    "dataset": "orders",
                    "measure": {"agg": "SUM", "field": "orders.amount"},
                    "filters": [{"segment": segment}],
                },
                "P",
            )
        elif hidden:
            # Existing unreadable records still retain references and must not be orphaned by cleanup.
            catalog.load_raw(
                namespace,
                dependent_kind,
                hidden_key,
                json.dumps(
                    {
                        "formatVersion": 1,
                        "kind": dependent_kind,
                        "revision": 1,
                        "document": {"name": "secretDependent", "segmentId": segment},
                    }
                ),
            )
        event = {
            "httpMethod": "DELETE",
            "resource": SEGMENT,
            "pathParameters": {"namespaceId": namespace, "segmentId": segment},
            "requestContext": {"authorizer": dict(USER)},
        }
        with (
            _grants({"resourceId": namespace, "role": "data-steward", "allowedMetrics": ["real"]}),
            patch("coa_metrics.api.evaluate_metrics._sources_registry", return_value=_Registry()),
        ):
            responses.append(metric_api_handler.handler(event, None))
        remaining = {item.segment_id for item in _catalog(namespace).segments(namespace)}
        assert (segment in remaining) is hidden
    assert responses[0]["statusCode"] == 204, responses
    assert responses[1]["statusCode"] == 409, responses
    assert json.loads(responses[1]["body"]) == {"code": "in_use", "message": IN_USE_MESSAGE}
    assert hidden_key not in responses[1]["body"]
    assert "secretRevenue" not in responses[1]["body"] and "secretDependent" not in responses[1]["body"]


def test_dataset_import_integrity_refusal_uses_the_same_body_for_a_relationship_dependent() -> None:
    catalog = _workspace(DELETED)
    dataset = next(item for item in catalog.datasets(DELETED) if item.name == "orders")
    original = catalog.store.get((DELETED, "dataset", dataset.name)).document
    changed = {**original, "fields": [field for field in original["fields"] if field["name"] != "customer_id"]}
    with _grants({"resourceId": DELETED, "role": "data-steward", "allowedMetrics": ["real"]}):
        status, body = _post(
            IMPORT,
            {
                "dataSourceId": "S1",
                "replace": True,
                "documents": [{"kind": "dataset", "key": dataset.name, "document": changed}],
            },
        )
    assert (status, body) == (400, {"code": "in_use", "message": IN_USE_MESSAGE})
    assert _catalog(DELETED).store.get((DELETED, "dataset", dataset.name)).document == original


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_metric_delete_integrity_refusal_never_names_a_dependent(bulk: bool) -> None:
    catalog = _workspace(DELETED)
    metric_id = next(item.metric_id for item in catalog.metrics(DELETED) if item.name == "revenue")
    catalog.load_raw(
        DELETED,
        "entity",
        "hiddenLegacyDependent",
        json.dumps(
            {
                "formatVersion": 1,
                "kind": "entity",
                "revision": 1,
                "document": {"name": "privateDependent", "metricId": metric_id},
            }
        ),
    )
    event = {
        "httpMethod": "POST" if bulk else "DELETE",
        "resource": "/namespaces/{namespaceId}/bulk-delete-metrics" if bulk else METRIC,
        "pathParameters": {"namespaceId": DELETED, **({} if bulk else {"name": "revenue"})},
        "queryStringParameters": {"view": "models"},
        "body": json.dumps({"names": ["revenue"]}) if bulk else None,
        "requestContext": {"authorizer": dict(USER)},
    }
    with (
        _grants({"resourceId": DELETED, "role": "data-steward", "allowedMetrics": ["revenue"]}),
        patch("coa_metrics.api.evaluate_metrics._sources_registry", return_value=_Registry()),
        patch("coa_metrics.api.bulk_delete_metrics._get_opensearch"),
        patch("coa_metrics.api.delete_metric._get_opensearch"),
        patch("coa_metrics.api.delete_metric._get_eventbridge"),
    ):
        response = metric_api_handler.handler(event, None)
    assert response["statusCode"] == 409, response
    assert json.loads(response["body"]) == {"code": "in_use", "message": IN_USE_MESSAGE}
    assert _catalog(DELETED).get_metric(DELETED, metric_id).name == "revenue"
