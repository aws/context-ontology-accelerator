# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Uploaded files use each codec’s admission and governed exports preserve its raw model."""

from __future__ import annotations

import copy
import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.export_metrics_response_content import (  # type: ignore[import-untyped]
    ExportMetricsResponseContent,
)
from coa_metrics import coa_native
from coa_metrics.api import interchange, metric_api_handler, metric_records
from coa_metrics.api.import_s3_key import upload_key

from .golden_compat import GRAPH_SOURCE, NAMESPACE, SQL_METRICS, SQL_SOURCE
from .governed_fixtures import AFFINITY, SQL_RECORD
from .test_metrics_interchange_dry_run import governed, send, store  # noqa: F401 (isolated store fixture)

pytestmark = [pytest.mark.unit]

UPLOAD_ID = "0b6a4a9e-2f0e-4a59-9d7c-2b1f4f0d7a11"


def export(source: str, **query: str) -> tuple[int, dict[str, Any]]:
    event = {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/export-metrics",
        "pathParameters": {"namespaceId": NAMESPACE},
        "queryStringParameters": {"documentFormat": "governed-documents", "dataSourceId": source, **query},
        "requestContext": {"authorizer": {"principalId": "caller"}},
    }
    response = metric_api_handler.handler(event, None)
    body = json.loads(response["body"])
    if response["statusCode"] == 200:
        ExportMetricsResponseContent.model_validate(body)
    return response["statusCode"], body


def native() -> dict[str, Any]:
    return {
        "format": coa_native.FORMAT,
        "formatVersion": 1,
        "schema": coa_native.SCHEMA_ID,
        "name": NAMESPACE,
        "documents": copy.deepcopy(AFFINITY["documents"]),
        "loss": [],
    }


@pytest.mark.parametrize("document_format", ("governed-documents", "coa-native", "ossie", "metric-records"))
def test_uploaded_synchronous_files_validate_without_writing(store, document_format: str) -> None:  # noqa: F811
    payloads = {
        "governed-documents": {k: v for k, v in governed().items() if k != "documentFormat"},
        "coa-native": native(),
        "ossie": {
            "version": "0.2.0.dev0",
            "name": NAMESPACE,
            "datasets": [
                {
                    "name": "orders",
                    "source": "sales.orders",
                    "primary_key": ["order_id"],
                    "fields": [
                        {
                            "name": "order_id",
                            "datatype": "String",
                            "expression": {
                                "dialects": [{"dialect": "ANSI_SQL", "expression": "order_id"}],
                            },
                        }
                    ],
                }
            ],
        },
        "metric-records": {"format": "coa-metric-records", "metrics": [SQL_RECORD]},
    }
    module = metric_records if document_format == "metric-records" else interchange
    key = upload_key(NAMESPACE, "caller", UPLOAD_ID, "file.json")
    with patch.object(module, "_read_from_s3", return_value=json.dumps(payloads[document_format])) as read:
        status, report = send(
            {
                "documentFormat": document_format,
                "s3Key": key,
                "dryRun": True,
                **({"dataSourceId": SQL_SOURCE["sourceId"]} if document_format == "ossie" else {}),
            }
        )
    assert status == 200 and report["result"]["validation"]["valid"] is True, report
    read.assert_called_once_with(key)
    assert store.updates == []


def test_governed_uploaded_controls_must_agree_before_admission(store) -> None:  # noqa: F811
    with patch.object(
        interchange,
        "_read_from_s3",
        return_value=json.dumps(
            {
                "dataSourceId": GRAPH_SOURCE["sourceId"],
                "documents": AFFINITY["documents"],
                "replace": False,
            }
        ),
    ):
        status, refusal = send(
            {
                "documentFormat": "governed-documents",
                "s3Key": upload_key(NAMESPACE, "caller", UPLOAD_ID, "file.json"),
                "replace": True,
            }
        )
    assert status == 400 and refusal["code"] == "conflicting_control"
    assert store.updates == []


def test_governed_export_round_trips_raw_graph_documents_with_one_source(store) -> None:  # noqa: F811
    assert send(governed())[0] == 200
    status, output = export(GRAPH_SOURCE["sourceId"])
    assert status == 200 and output["documentFormat"] == "governed-documents", output
    document = json.loads(output["content"])
    assert document["dataSourceId"] == GRAPH_SOURCE["sourceId"]
    assert {(d["kind"], d["key"]) for d in document["documents"]} == {
        (d["kind"], d["key"]) for d in AFFINITY["documents"]
    }
    assert send({"documentFormat": "governed-documents", "content": output["content"], "replace": True})[0] == 200


def test_governed_export_refuses_to_rebind_a_mixed_source_namespace(store) -> None:  # noqa: F811
    assert send(governed())[0] == 200
    assert (
        send(
            {
                "documentFormat": "governed-documents",
                "dataSourceId": SQL_SOURCE["sourceId"],
                "documents": SQL_METRICS,
            }
        )[0]
        == 200
    )
    status, refusal = export(GRAPH_SOURCE["sourceId"])
    assert status == 400 and refusal["code"] == "multiple_data_sources", refusal
    assert "content" not in refusal and "downloadUrl" not in refusal


def test_governed_export_handles_unavailable_catalog_without_raising(store) -> None:  # noqa: F811
    from coa_metrics.api import model_admission

    with patch.object(model_admission, "export_namespace", side_effect=RuntimeError("catalog unavailable")):
        status, refusal = export(GRAPH_SOURCE["sourceId"])
    assert status == 503 and "content" not in refusal and "downloadUrl" not in refusal
