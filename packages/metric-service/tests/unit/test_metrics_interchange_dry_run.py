# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Admission checks roll back every format; only a durable import publishes metrics."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.refusals import REVISION_CONFLICT, ModelError
from coa_common.response import api_response
from coa_control_plane_server.models.import_metrics_response_content import (  # type: ignore[import-untyped]
    ImportMetricsResponseContent,
)
from coa_metrics import coa_native, metric_grant
from coa_metrics.api import create_metric, metric_api_handler

from .golden_compat import GRAPH_SOURCE, NAMESPACE, SQL_METRICS, local_store
from .governed_fixtures import AFFINITY, FRAGMENT_RECORD, SQL_RECORD
from .test_governed_store import FakeNeptune

pytestmark = [pytest.mark.unit]


@pytest.fixture
def store() -> Iterator[FakeNeptune]:
    with local_store() as fake, patch.object(create_metric, "_neptune", None):
        yield fake


def send(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    request = {
        "httpMethod": "POST",
        "resource": "/namespaces/{namespaceId}/import-metrics",
        "pathParameters": {"namespaceId": NAMESPACE},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "caller", "email": "caller"}},
    }
    response = metric_api_handler.handler(request, None)
    body = json.loads(response["body"])
    if response["statusCode"] == 200:
        parsed = ImportMetricsResponseContent.from_dict(body)
        assert parsed is not None and parsed.result.actual_instance is not None
    return response["statusCode"], body


def governed(**controls: Any) -> dict[str, Any]:
    return {
        "documentFormat": "governed-documents",
        "dataSourceId": GRAPH_SOURCE["sourceId"],
        "documents": copy.deepcopy(AFFINITY["documents"]),
        **controls,
    }


def records(*items: dict[str, Any], **controls: Any) -> dict[str, Any]:
    return {
        "documentFormat": "metric-records",
        "content": json.dumps({"format": "coa-metric-records", "metrics": items}),
        **controls,
    }


def test_governed_validation_and_refusal_write_nothing(store: FakeNeptune) -> None:
    assert send(governed(dryRun=True)) == (
        200,
        {"documentFormat": "governed-documents", "result": {"validation": {"valid": True}}},
    )
    broken = governed(dryRun=True)
    segment = next(item for item in broken["documents"] if item["kind"] == "segment")
    segment["document"]["body"]["sparql"]["text"] = "SELECT"
    status, body = send(broken)
    assert status == 200 and body["result"]["validation"]["valid"] is False
    assert store.updates == []


def test_record_validation_stages_the_batch_without_publication(
    store: FakeNeptune, monkeypatch: pytest.MonkeyPatch
) -> None:
    published: list[str] = []

    def publish(namespace: str, metrics: list[Any]) -> list[str]:
        assert store.updates, "publication precedes durable flush"
        published.extend(metric.name for metric in metrics)
        return []

    monkeypatch.setattr(create_metric, "publish", publish)
    status, validation = send(records(SQL_RECORD, FRAGMENT_RECORD, dryRun=True))
    assert status == 200 and validation["documentFormat"] == "metric-records"
    verdict = validation["result"]["validation"]
    assert verdict["valid"] is True
    assert store.updates == [] and published == []
    status, body = send(records(SQL_RECORD, FRAGMENT_RECORD))
    assert status == 200 and body["result"]["metricRecords"]["created"] == ["order_count", "affinity_to"]
    assert body["result"]["metricRecords"]["warnings"] == verdict.get("warnings", [])
    assert store.updates and published == ["order_count", "affinity_to"]


def test_record_refusals_keep_all_paths_and_write_nothing(store: FakeNeptune) -> None:
    bad = copy.deepcopy(FRAGMENT_RECORD)
    bad["fragment"]["filters"][0]["param"] = "not_declared"
    status, body = send(records(SQL_RECORD, SQL_RECORD, bad, dryRun=True))
    report = body["result"]["validation"]
    assert status == 200 and report["valid"] is False
    assert len(report["refusals"]) == 2
    assert report["refusals"][0]["path"] == "/metrics/1/name"
    assert report["refusals"][1]["path"].startswith("/metrics/2/fragment/filters/0")
    assert store.updates == []


def test_failed_indexing_keeps_committed_records_and_still_announces_the_batch(store: FakeNeptune) -> None:
    with (
        patch.object(create_metric, "_get_eventbridge") as eventbridge,
        patch.object(create_metric, "_get_opensearch") as opensearch,
    ):
        opensearch.return_value.embed_metrics.return_value = ["order_count", "affinity_to"]
        status, body = send(records(SQL_RECORD, FRAGMENT_RECORD))
    assert status == 200 and body["result"]["metricRecords"]["created"] == ["order_count", "affinity_to"]
    (call,) = opensearch.return_value.embed_metrics.call_args_list
    assert [metric.name for metric in call.args[1]] == ["order_count", "affinity_to"]
    (sent,) = eventbridge.return_value.put_events.call_args_list
    assert [json.loads(e["Detail"])["metricName"] for e in sent.kwargs["Entries"]] == ["order_count", "affinity_to"]
    assert store.updates
    for name in ("order_count", "affinity_to"):
        response = metric_api_handler.handler(
            {
                "httpMethod": "GET",
                "resource": "/namespaces/{namespaceId}/metrics/{name}",
                "pathParameters": {"namespaceId": NAMESPACE, "name": name},
                "queryStringParameters": {"view": "models"},
                "requestContext": {"authorizer": {"principalId": "caller"}},
            },
            None,
        )
        assert response["statusCode"] == 200, response
        assert json.loads(response["body"])["model"]["name"] == name


def test_hidden_record_name_validates_as_missing_but_actual_import_protects_it(
    store: FakeNeptune, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deny-all caller gets the same refusal for an existing or new target, including dry runs."""
    monkeypatch.setattr(create_metric, "publish", lambda *args: [])
    assert send(records(SQL_RECORD))[0] == 200
    writes = len(store.updates)
    grant = metric_grant.MetricGrant("ImportMetrics", NAMESPACE, frozenset(), True)
    monkeypatch.setattr(metric_grant, "for_caller", lambda *args: grant)
    absent = {**SQL_RECORD, "name": "not_stored"}
    for target in (SQL_RECORD, absent):
        for dry_run in (False, True):
            assert send(records(target, dryRun=dry_run)) == (403, {"message": "Access denied"})
            assert len(store.updates) == writes


@pytest.mark.parametrize("dry_run", (False, True))
def test_native_sql_refusal_rolls_back_the_entire_file_and_extensions(store: FakeNeptune, dry_run: bool) -> None:
    document = {
        "format": coa_native.FORMAT,
        "schema": coa_native.SCHEMA_ID,
        "formatVersion": coa_native.FORMAT_VERSION,
        "name": "mixed",
        "documents": [*AFFINITY["documents"], *SQL_METRICS],
        "loss": [],
        "carried": [{"path": "metric:revenue", "items": [{"vendor_name": "other", "extension": {"kept": 1}}]}],
    }
    status, body = send({"documentFormat": "coa-native", "content": json.dumps(document), "dryRun": dry_run})
    report = body["result"]["validation"] if dry_run else body
    assert status == (200 if dry_run else 400), body
    assert report["code"] == "sql_in_coa_native"
    assert store.updates == []


@pytest.mark.parametrize("status", (403, 503))
@pytest.mark.parametrize("uploaded", (False, True))
def test_records_use_one_shared_grant_refusal_before_upload_or_catalog(
    monkeypatch: pytest.MonkeyPatch, status: int, uploaded: bool
) -> None:
    calls: list[str] = []
    expected = api_response(status, {"message": "grant refused"})

    def refused(event: Any, namespace: str, surface: str) -> Any:
        calls.append(surface)
        raise metric_grant.GrantRefusedError("unavailable", expected)

    monkeypatch.setattr(metric_grant, "for_caller", refused)
    body = {"documentFormat": "metric-records"}
    body.update({"s3Key": f"{NAMESPACE}/imports/file"} if uploaded else {"content": "not yet parsed"})
    assert send(body) == (status, {"message": "grant refused"})
    assert calls == ["ImportMetrics"]


@pytest.mark.parametrize("document_format", ("governed-documents", "coa-native", "ossie", "metric-records"))
@pytest.mark.parametrize("dry_run", (False, True))
def test_every_metric_target_reaches_one_authorization_seam_before_catalog(
    store: FakeNeptune, document_format: str, dry_run: bool
) -> None:
    from coa_metrics.api import model_admission

    payloads = {
        "governed-documents": governed(),
        "coa-native": {
            "documentFormat": "coa-native",
            "content": json.dumps(
                {
                    "format": coa_native.FORMAT,
                    "documents": AFFINITY["documents"],
                    "loss": [],
                }
            ),
        },
        "ossie": {
            "documentFormat": "ossie",
            "content": json.dumps(
                {
                    "version": "0.2.0.dev0",
                    "name": NAMESPACE,
                    "metrics": [{"name": "revenue"}],
                }
            ),
        },
        "metric-records": records(SQL_RECORD),
    }
    expected = {
        "governed-documents": ("appAffinity", "appAffinity"),
        "coa-native": ("appAffinity", "appAffinity"),
        "ossie": ("revenue", ""),
        "metric-records": ("order_count", ""),
    }
    targets: list[model_admission.WriteTarget] = []

    def refuse(grant: metric_grant.MetricGrant, selected: list[model_admission.WriteTarget]) -> Any:
        targets.extend(selected)
        raise metric_grant.GrantRefusedError("forbidden", api_response(403, {"message": "forbidden"}))

    with (
        patch.object(model_admission, "authorize_write_targets", side_effect=refuse) as authorize,
        patch.object(model_admission, "ImportAttempt", side_effect=AssertionError("catalog read before authorization")),
    ):
        assert send({**payloads[document_format], "dryRun": dry_run}) == (403, {"message": "forbidden"})
    authorize.assert_called_once()
    assert expected[document_format] in {(target.name, target.object_id) for target in targets}
    assert store.updates == []


@pytest.mark.parametrize(
    "failure, expected",
    [(RuntimeError("write unavailable"), 503), (ModelError(REVISION_CONFLICT, "namespace changed"), 409)],
)
def test_failed_outer_record_flush_publishes_nothing(store: FakeNeptune, failure: Exception, expected: int) -> None:
    with (
        patch("coa_metrics.neptune_client._sparql_update", side_effect=failure),
        patch.object(create_metric, "publish") as publish,
    ):
        status, body = send(records(SQL_RECORD, FRAGMENT_RECORD))
    assert status == expected and "result" not in body
    if expected == 409:
        assert body["code"] == "revision_conflict"
    publish.assert_not_called()
    assert store.updates == []
