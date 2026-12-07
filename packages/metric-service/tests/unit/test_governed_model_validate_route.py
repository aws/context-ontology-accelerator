# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The governed-documents ImportMetrics dry run writes nothing.

POST /namespaces/{namespaceId}/import-metrics takes documentFormat=governed-documents and dryRun=true in the body
and answers whether that import would be admitted, with the import's own refusal code. The console checks a
SPARQL segment before saving it; the rules stay the shared catalog's. Not one update reaches the store.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.import_metrics_request_content import (  # type: ignore[import-untyped]
    ImportMetricsRequestContent,
)
from coa_control_plane_server.models.metric_import_validation_report import (  # type: ignore[import-untyped]
    MetricImportValidationReport,
)
from coa_metrics.api import evaluate_metrics

from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import FakeNeptune, neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit]

REPO = Path(__file__).resolve().parents[4]
CATALOG = json.loads((REPO / "packages/metric-graph/tests/fixtures/affinity/demo_catalog.json").read_text())
SOURCE = CATALOG["source"]
IMPORT_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
VALIDATE_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents&dryRun=true"
SCHEMA = "https://example.test/affinity/schema/"


def _send(resource: str, body: object, namespace: str = "N1") -> tuple[int, Any]:
    event = {
        "httpMethod": "POST",
        "resource": resource,
        "pathParameters": {"namespaceId": namespace},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with patch.object(
        evaluate_metrics,
        "_sources_registry",
        return_value=_Sources({SOURCE["sourceId"]: {**SOURCE, "status": "APPROVED"}}),
    ):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _body(documents: list[dict[str, Any]] | None = None, **overrides: Any) -> dict[str, Any]:
    docs = CATALOG["documents"] if documents is None else documents
    return {"dataSourceId": SOURCE["sourceId"], "documents": docs, "loss": [], **overrides}


def _with_body(text: str) -> list[dict[str, Any]]:
    documents = copy.deepcopy(CATALOG["documents"])
    segment = next(d for d in documents if d["key"] == "appAffinity")
    segment["document"]["body"]["sparql"]["text"] = text
    return documents


def test_an_admissible_import_is_valid_and_nothing_is_written(neptune: FakeNeptune) -> None:  # noqa: F811  (the imported fixture)
    assert _send(VALIDATE_ROUTE, _body()) == (200, {"valid": True})
    assert neptune.updates == []
    status, segments = _send_get_segments()
    assert (status, segments) == (200, [])


def _send_get_segments() -> tuple[int, list[str]]:
    event = {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/segments",
        "pathParameters": {"namespaceId": "N1"},
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with patch.object(
        evaluate_metrics,
        "_sources_registry",
        return_value=_Sources({SOURCE["sourceId"]: {**SOURCE, "status": "APPROVED"}}),
    ):
        response = dispatch(event, None)
    body = json.loads(response["body"])
    return response["statusCode"], sorted(s["name"] for s in body.get("segments", []))


@pytest.mark.parametrize(
    "text",
    [
        "SELECT ?member WHERE { ?member ?p ?o }",  # a whole query, not a WHERE group
        f"?member <{SCHEMA}appAffinity> ?a . FILTER (?unbound > 1)",  # a filter on an unbound variable
        f"?other <{SCHEMA}appAffinity> ?a .",  # the member variable is never bound
    ],
)
def test_a_refused_body_is_invalid_with_the_import_s_own_code(neptune: FakeNeptune, text: str) -> None:  # noqa: F811
    status, answer = _send(VALIDATE_ROUTE, _body(_with_body(text)))
    import_status, refusal = _send(IMPORT_ROUTE, _body(_with_body(text)))
    assert import_status == 400, refusal
    assert (status, answer) == (200, {"valid": False, "code": refusal["code"], "message": refusal["message"]})
    assert neptune.updates == []


def test_a_duplicate_is_invalid_unless_replace_is_asked(neptune: FakeNeptune) -> None:  # noqa: F811  (the imported fixture)
    assert _send(IMPORT_ROUTE, _body())[0] == 200
    written = len(neptune.updates)
    status, answer = _send(VALIDATE_ROUTE, _body())
    assert (status, answer["valid"], answer["code"]) == (200, False, "duplicate_name")
    assert _send(VALIDATE_ROUTE, _body(replace=True)) == (200, {"valid": True})
    assert len(neptune.updates) == written


@pytest.mark.usefixtures("neptune")
def test_an_unregistered_source_or_namespace_is_a_404_as_on_import() -> None:
    assert _send(VALIDATE_ROUTE, _body(dataSourceId="nope"))[0] == 404
    assert _send(VALIDATE_ROUTE, _body(), namespace="N2")[0] == 404


@pytest.mark.usefixtures("neptune")
@pytest.mark.parametrize("body", [None, [], {"dataSourceId": "affinity_graph"}, {"documents": []}])
def test_a_malformed_body_is_a_400(body: object) -> None:
    assert _send(VALIDATE_ROUTE, body)[0] == 400


@pytest.mark.usefixtures("neptune")
def test_the_call_and_the_answers_are_the_smithy_shapes() -> None:
    ImportMetricsRequestContent.model_validate({"documentFormat": "governed-documents", "dryRun": True, **(_body())})
    MetricImportValidationReport.model_validate(_send(VALIDATE_ROUTE, _body())[1])
    MetricImportValidationReport.model_validate(_send(VALIDATE_ROUTE, _body(_with_body("SELECT")))[1])
