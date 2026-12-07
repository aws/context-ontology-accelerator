# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""POST .../import-metrics with body documentFormat=governed-documents writes the deployed EvaluateMetrics store.

No deployed route wrote the governed store before this one (only the dev-only local API did), so a fresh stack's
Evaluate page had nothing to answer from. The route takes the namespace's registered source by id, as the local
API's demo load does, and imports the documents all or nothing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.governed_documents_import_report import (  # type: ignore[import-untyped]
    GovernedDocumentsImportReport,
)
from coa_control_plane_server.models.import_metrics_request_content import (  # type: ignore[import-untyped]
    ImportMetricsRequestContent,
)
from coa_metrics.api import evaluate_metrics

from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

IMPORT_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
AFFINITY = json.loads((FIXTURES / "affinity_demo" / "demo_catalog.json").read_text())
SOURCE = AFFINITY["source"]


def _send(method: str, resource: str, namespace: str, body: object = None) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": namespace},
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with patch.object(
        evaluate_metrics,
        "_sources_registry",
        return_value=_Sources({SOURCE["sourceId"]: {**SOURCE, "status": "APPROVED"}}),
    ):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _import(namespace: str = "N1", **overrides: Any) -> tuple[int, Any]:
    body = {"dataSourceId": SOURCE["sourceId"], "documents": AFFINITY["documents"], "loss": [], **overrides}
    return _send("POST", IMPORT_ROUTE, namespace, body)


def _segment_names() -> list[str]:
    status, body = _send("GET", "/namespaces/{namespaceId}/segments", "N1")
    assert status == 200, body
    return sorted(s["name"] for s in body["segments"])


def test_the_import_route_writes_the_governed_store() -> None:
    assert _import() == (200, {"imported": len(AFFINITY["documents"]), "refused": []})
    assert _segment_names() == ["appAffinity", "brandAffinity", "genreAffinity", "networkAffinity"]


def test_an_import_is_one_store_update_and_so_is_a_replace(neptune: Any) -> None:  # noqa: F811
    before = len(neptune.updates)
    assert _import()[0] == 200
    assert len(neptune.updates) == before + 1
    assert _import(replace=True)[0] == 200
    assert len(neptune.updates) == before + 2


def test_an_unregistered_source_is_a_404_and_nothing_is_written() -> None:
    assert _import(dataSourceId="nope") == (404, {"message": "source 'nope' is not registered in namespace 'N1'"})
    assert _segment_names() == []


def test_an_unknown_namespace_is_a_404() -> None:
    assert _import("N2") == (404, {"message": "namespace 'N2' was not found"})


def test_a_refused_document_is_a_typed_400_and_nothing_is_written() -> None:
    documents = json.loads(json.dumps(AFFINITY["documents"]))
    for item in documents:
        item["document"].pop("absence", None)
    status, body = _import(documents=documents)
    assert (status, body["code"], "absence" in body["message"]) == (400, "schema_validation", True), body
    assert _segment_names() == []


@pytest.mark.parametrize("body", [None, [], {"dataSourceId": "affinity_graph"}, {"documents": []}])
def test_a_malformed_body_is_a_400(body: object) -> None:
    status, _ = _send("POST", IMPORT_ROUTE, "N1", body)
    assert status == 400


def test_the_import_call_and_answer_are_the_smithy_shapes() -> None:
    ImportMetricsRequestContent.model_validate(
        {
            "documentFormat": "governed-documents",
            **({"dataSourceId": SOURCE["sourceId"], "documents": AFFINITY["documents"], "loss": []}),
        }
    )
    status, body = _import()
    assert status == 200
    GovernedDocumentsImportReport.model_validate(body)


def test_contract_todays_body_behaves_exactly_as_before() -> None:
    """The body every caller sends today (no replace) imports, then refuses a repeat as a duplicate."""
    todays = {"dataSourceId": SOURCE["sourceId"], "documents": AFFINITY["documents"], "loss": []}
    ImportMetricsRequestContent.model_validate({"documentFormat": "governed-documents", **(todays)})
    assert _send("POST", IMPORT_ROUTE, "N1", todays) == (200, {"imported": len(AFFINITY["documents"]), "refused": []})
    status, body = _send("POST", IMPORT_ROUTE, "N1", todays)
    assert (status, body["code"]) == (400, "duplicate_name"), body
    assert _segment_names() == ["appAffinity", "brandAffinity", "genreAffinity", "networkAffinity"]


@pytest.mark.parametrize("flag", ["true", 1, None, {}])
def test_a_replace_that_is_not_a_boolean_is_a_400(flag: object) -> None:
    assert _import(replace=flag)[0] == 400
    assert _segment_names() == []
