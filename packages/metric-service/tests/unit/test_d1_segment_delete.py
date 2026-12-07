# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""DELETE /namespaces/{namespaceId}/segments/{segmentId} deletes one governed segment.

The console's graph metrics are a workspace's governed segments with a SPARQL body; until now nothing could delete
one short of deleting the workspace. The route deletes the segment by id, SQL or graph alike, and nothing else: a
missing id is GetSegment's 404, a segment another governed object uses (a metric's filter) is refused 409 with nothing
deleted, and another workspace is never touched.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics, metric_api_handler

from .test_d1_deletes_clean_up import DELETED, KEPT, _Registry, _subjects, _workspace
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

IN_USE_MESSAGE = "Other objects depend on this one; remove those references first."

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

SEGMENT = "/namespaces/{namespaceId}/segments/{segmentId}"


def _send(method: str, namespace: str, segment_id: str) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": SEGMENT,
        "pathParameters": {"namespaceId": namespace, "segmentId": segment_id},
        "body": None,
        "requestContext": {"authorizer": {"principalId": "owner"}},
    }
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()):
        response = metric_api_handler.handler(event, None)
    return response["statusCode"], json.loads(response["body"] or "null")


def _segment_id(catalog: Catalog, namespace: str, name: str) -> str:
    return next(s.segment_id for s in catalog.segments(namespace) if s.name == name)


def _segments(namespace: str) -> list[str]:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([namespace]), require_segment_semantics=False)
    return sorted(s.name for s in catalog.segments(namespace))


def test_a_graph_segment_delete_removes_that_segment_only() -> None:
    catalog = _workspace(DELETED)
    _workspace(KEPT)
    kept_before, segments_before = _subjects(KEPT), _segments(DELETED)
    segment_id = _segment_id(catalog, DELETED, "appAffinity")
    status, _ = _send("DELETE", DELETED, segment_id)
    assert status == 204
    assert _send("GET", DELETED, segment_id) == (404, {"message": f"segment {segment_id!r} was not found"})
    assert _segments(DELETED) == [s for s in segments_before if s != "appAffinity"]
    assert _subjects(KEPT) == kept_before


def test_a_sql_segment_delete_removes_it_too() -> None:
    catalog = _workspace(DELETED)
    segment_id = _segment_id(catalog, DELETED, "real")
    assert _send("DELETE", DELETED, segment_id)[0] == 204
    assert "real" not in _segments(DELETED)


def test_a_missing_segment_is_get_segment_s_404() -> None:
    _workspace(DELETED)
    before = _subjects(DELETED)
    made_up = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    assert _send("DELETE", DELETED, made_up) == _send("GET", DELETED, made_up)
    assert _send("DELETE", DELETED, made_up)[0] == 404
    assert _subjects(DELETED) == before


def test_a_segment_another_object_uses_is_refused_and_kept() -> None:
    """A metric filtered by the segment: generic 409 in_use; the segment and the metric both stay."""
    catalog = _workspace(DELETED)
    segment_id = _segment_id(catalog, DELETED, "real")
    metric = catalog.create_metric(
        DELETED,
        {
            "name": "real_revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "filters": [{"segment": segment_id}],
        },
        "P",
    )
    status, body = _send("DELETE", DELETED, segment_id)
    assert (status, body) == (409, {"code": "in_use", "message": IN_USE_MESSAGE})
    assert metric.metric_id not in body["message"]
    assert "real" in _segments(DELETED)


def test_the_model_declares_delete_segment() -> None:
    """The Smithy model (and so the OpenAPI that API Gateway deploys) declares the route on the control plane."""
    models = Path(__file__).resolve().parents[4] / "models" / "src" / "main" / "smithy"
    metric_service = (models / "metric-service.smithy").read_text()
    assert f'@http(method: "DELETE", uri: "{SEGMENT}", code: 204)' in metric_service
    assert re.search(r"^\s+DeleteSegment$", (models / "control-plane.smithy").read_text(), re.MULTILINE)


def test_a_segment_an_already_broken_metric_references_is_still_refused() -> None:
    """Real_rev filters by real and is broken already (its measure field is gone); deleting real would leave
    it naming a deleted segment, so the delete is refused 409 all the same, and nothing is deleted."""
    catalog = _workspace(DELETED)
    segment_id = _segment_id(catalog, DELETED, "real")
    document = {
        "name": "real_rev",
        "dataset": "orders",
        "measure": {"agg": "SUM", "field": "orders.gone_column"},
        "filters": [{"segment": segment_id}],
    }
    raw = json.dumps({"formatVersion": 1, "kind": "metric", "revision": 1, "document": document})
    catalog.load_raw(DELETED, "metric", "01J00000000000000000000M09", raw)
    status, body = _send("DELETE", DELETED, segment_id)
    assert status == 409 and body["code"] == "in_use"
    assert "real" in _segments(DELETED)
