# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed deletes enforce the caller's metric grants.

DeleteMetric (DELETE /namespaces/{namespaceId}/metrics/{name}) deletes any kind by name, a governed-only metric too,
and a metric with both a governed and a legacy definition whole; with ``?view=metrics`` it deletes a raw SQL metric
only, as v0.3.11. DeleteSegment
(DELETE /namespaces/{namespaceId}/segments/{segmentId}) deletes one governed segment by id. A missing object is 404, a
refused delete is 409 with nothing deleted, and another workspace is never touched. Both routes apply the caller's
allowedMetrics grant (a segment by name or id, a metric by name): a caller whose grant hides the object gets exactly
the missing one's 404, and the object stays. The grant is read for real over a stubbed DynamoDB, as in
test_allowed_metrics.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import IN_USE, ModelError
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics, metric_api_handler
from coa_metrics.neptune_client import MetricNeptuneClient

from .test_allowed_metrics import USER, _grants
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401  (the RRM table and DAO stub, autouse)
from .test_d1_deletes_clean_up import DELETED, KEPT, _legacy_revenue, _Registry, _subjects, _workspace
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune"), pytest.mark.real_metric_grants]

SEGMENT = "/namespaces/{namespaceId}/segments/{segmentId}"
METRIC = "/namespaces/{namespaceId}/metrics/{name}"


def _send(
    method: str, resource: str, namespace: str, key: str, *, identity: bool = True, view: str | None = "models"
) -> tuple[int, Any]:
    """A delete; a metric's through ``view=models`` (any kind) unless another ``view`` is given."""
    label = "segmentId" if resource == SEGMENT else "name"
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": namespace, label: key},
        "queryStringParameters": {"view": view} if resource == METRIC and view else None,
        "body": None,
        "requestContext": {"authorizer": dict(USER)} if identity else {},
    }
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()),
        patch("coa_metrics.api.delete_metric._get_opensearch"),
        patch("coa_metrics.api.delete_metric._get_eventbridge"),
    ):
        response = metric_api_handler.handler(event, None)
    return response["statusCode"], json.loads(response["body"] or "null")


def _catalog(namespace: str) -> Catalog:
    return Catalog(store=governed_store.NeptuneEnvelopeStore([namespace]), require_segment_semantics=False)


def _metric_id(catalog: Catalog, namespace: str, name: str) -> str:
    return next(m.metric_id for m in catalog.metrics(namespace) if m.name == name)


def _segment_id(catalog: Catalog, namespace: str, name: str) -> str:
    return next(s.segment_id for s in catalog.segments(namespace) if s.name == name)


def _grant(*allowed: str) -> Any:
    return _grants({"resourceId": DELETED, "role": "data-steward", "allowedMetrics": list(allowed)})


UNRESTRICTED = {"resourceId": DELETED, "role": "data-steward"}


MISSING = {"message": "Metric not found in namespace"}


def _missing(kind: str, key: str) -> dict[str, str]:
    return MISSING if kind == "metric" else {"message": f"{kind} {key!r} was not found"}


def _key(route: str, catalog: Catalog) -> str:
    return _segment_id(catalog, DELETED, "appAffinity") if route == SEGMENT else "revenue"


def test_a_governed_only_metric_is_deleted_by_name() -> None:
    _workspace(DELETED)
    _workspace(KEPT)
    kept_before = _subjects(KEPT)
    assert MetricNeptuneClient().get_metric(DELETED, "revenue") is None  # governed only
    with _grants(UNRESTRICTED):
        assert _send("DELETE", METRIC, DELETED, "revenue", view="metrics") == (404, MISSING)  # v0.3.11: raw SQL only
        assert _send("DELETE", METRIC, DELETED, "revenue") == (204, {})
        assert _send("DELETE", METRIC, DELETED, "revenue") == (404, MISSING)
    assert "revenue" not in [m.name for m in _catalog(DELETED).metrics(DELETED)]
    assert _catalog(DELETED).segments(DELETED) and _catalog(DELETED).datasets(DELETED)
    assert _subjects(KEPT) == kept_before


def test_a_metric_with_both_definitions_is_deleted_whole() -> None:
    _workspace(DELETED)
    _legacy_revenue(DELETED)
    with _grants(UNRESTRICTED):
        assert _send("DELETE", METRIC, DELETED, "revenue") == (204, {})
    assert "revenue" not in [m.name for m in _catalog(DELETED).metrics(DELETED)]
    assert MetricNeptuneClient().get_metric(DELETED, "revenue") is None


def test_a_missing_metric_is_404_and_deletes_nothing() -> None:
    _workspace(DELETED)
    before = _subjects(DELETED)
    with _grants(UNRESTRICTED):
        assert _send("DELETE", METRIC, DELETED, "made_up") == (404, MISSING)
    assert _subjects(DELETED) == before


def test_a_refused_governed_metric_delete_deletes_nothing() -> None:
    """The catalog's in_use refusal (injected: no object can reference a metric today) is 409, nothing deleted."""
    _workspace(DELETED)
    with (
        _grants(UNRESTRICTED),
        patch.object(
            Catalog,
            "delete",
            side_effect=ModelError(IN_USE, "the change would break ['segment:s1']", dependents=["segment:s1"]),
        ),
        patch.object(Catalog, "delete_all", side_effect=ModelError(IN_USE, "the change would break ['segment:s1']")),
    ):
        status, body = _send("DELETE", METRIC, DELETED, "revenue")
    assert status == 409 and body["code"] == "in_use"
    assert "revenue" in [m.name for m in _catalog(DELETED).metrics(DELETED)]


@pytest.mark.parametrize("route", [SEGMENT, METRIC])
def test_an_object_the_grant_hides_is_the_missing_one(route: str) -> None:
    """A grant that does not name the object: the missing one's 404, and the object stays."""
    catalog = _workspace(DELETED)
    key = _key(route, catalog)
    before = _subjects(DELETED)
    with _grant("cost"):
        assert _send("DELETE", route, DELETED, key) == (404, _missing("segment" if route == SEGMENT else "metric", key))
    assert _subjects(DELETED) == before


@pytest.mark.parametrize("route", [SEGMENT, METRIC])
def test_an_object_the_grant_names_is_deleted(route: str) -> None:
    catalog = _workspace(DELETED)
    key = _key(route, catalog)
    with _grant("appAffinity" if route == SEGMENT else "revenue"):
        assert _send("DELETE", route, DELETED, key) == (204, {})


def test_a_segment_the_grant_names_by_id_is_deleted() -> None:
    catalog = _workspace(DELETED)
    key = _segment_id(catalog, DELETED, "appAffinity")
    with _grant(key):
        assert _send("DELETE", SEGMENT, DELETED, key) == (204, {})


@pytest.mark.parametrize("route", [SEGMENT, METRIC])
def test_a_governed_delete_without_caller_identity_fails_closed(route: str) -> None:
    catalog = _workspace(DELETED)
    key = _key(route, catalog)
    before = _subjects(DELETED)
    with _grants(UNRESTRICTED):
        status, _ = _send("DELETE", route, DELETED, key, identity=False)
    assert status == 403
    assert _subjects(DELETED) == before


def test_an_unrelated_unreadable_record_does_not_block_a_metric_delete() -> None:
    """Breakage that was there before the delete (a record that does not read) does not refuse it."""
    catalog = _workspace(DELETED)
    catalog.load_raw(
        DELETED, "segment", "corrupt", '{"formatVersion": 1, "kind": "segment", "revision": 1, "document": 7}'
    )
    with _grants(UNRESTRICTED):
        assert _send("DELETE", METRIC, DELETED, "revenue") == (204, {})
    assert "revenue" not in [m.name for m in _catalog(DELETED).metrics(DELETED)]


def test_the_model_has_one_metric_delete() -> None:
    models = Path(__file__).resolve().parents[4] / "models" / "src" / "main" / "smithy"
    assert "DeleteGovernedMetric" not in (models / "metric-service.smithy").read_text()
    assert "DeleteGovernedMetric" not in (models / "control-plane.smithy").read_text()
