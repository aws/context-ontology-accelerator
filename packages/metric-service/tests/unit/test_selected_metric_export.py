# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Selected multi-metric exports through the router and a local SPARQL store."""

from __future__ import annotations

import copy
import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.export_metrics_response_content import ExportMetricsResponseContent
from coa_metrics import governed_store, ossie
from coa_metrics.api import evaluate_metrics, metric_api_handler
from coa_metrics.api.import_osi import _osi_metric_to_definition
from coa_metrics.osi_parser import parse_osi_yaml

from .test_d1_deletes_clean_up import DELETED as NS
from .test_d1_deletes_clean_up import _Registry, _workspace
from .test_governed_store import neptune  # noqa: F401
from .test_metric_view_model import FRAGMENT_ID, SPEC, _fragment_envelope, _main_subject

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]
ROUTE = "/namespaces/{namespaceId}/export-metrics"


@pytest.fixture(autouse=True)
def _mixed_namespace(neptune: object) -> None:  # noqa: F811
    catalog = _workspace(NS)
    households = {"agg": "COUNT", "field": "households.household"}
    catalog.create_metric(NS, {"name": "households_total", "dataset": "households", "measure": households}, "P")
    _fragment_envelope()
    _main_subject()
    _main_subject("other_orders")
    store = governed_store.NeptuneEnvelopeStore([NS])
    document = copy.deepcopy(store.get((NS, "metric", FRAGMENT_ID)).document)
    document["name"] = "paid_again"
    store.put((NS, "metric", "01J000000000000000000000002"), document, 1, {"definedBy": "P", "updatedBy": "P"})
    store.flush()


def _export(document_format: str, names: list[str] | None = None, *, unified: bool = True) -> dict[str, Any]:
    query = {"format": "inline"}
    if unified:
        query["documentFormat"] = document_format
    event: dict[str, Any] = {
        "httpMethod": "GET",
        "resource": ROUTE if unified else ROUTE.replace("export-metrics", "export-osi"),
        "pathParameters": {"namespaceId": NS},
        "queryStringParameters": query,
        "requestContext": {"authorizer": {"principalId": "owner"}},
    }
    if names:
        query["names"] = names[-1]
        event["multiValueQueryStringParameters"] = {"names": names}
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()):
        response = metric_api_handler.handler(event, None)
    body = json.loads(response["body"])
    assert response["statusCode"] == 200, body
    if unified:
        assert body["documentFormat"] == document_format
        ExportMetricsResponseContent.model_validate(body)
    return body


@pytest.mark.parametrize("unified", [False, True], ids=["export-osi", "export-metrics"])
@pytest.mark.parametrize(
    "names",
    [
        pytest.param(["orders_total", "other_orders"], id="raw-pair"),
        pytest.param(["paid_with", "paid_again"], id="fragment-pair"),
        pytest.param(["orders_total", "paid_with"], id="raw-and-fragment"),
        pytest.param(["orders_total", "other_orders", "paid_with", "paid_again"], id="all-four"),
    ],
)
def test_selected_raw_and_fragment_metrics_export_together(names: list[str], unified: bool) -> None:
    parsed = parse_osi_yaml(_export("osi", names, unified=unified)["content"])
    assert not parsed.errors
    assert parsed.document is not None
    assert sorted(metric.name for metric in parsed.document.metrics) == sorted(names)
    for metric in parsed.document.metrics:
        restored = _osi_metric_to_definition(metric, parsed.document, "owner")
        if metric.name in {"paid_with", "paid_again"}:
            assert restored.fragment == SPEC
            assert restored.expression_dialects == []
        else:
            assert restored.fragment is None
            assert restored.expression_dialects[0].expression == "SELECT SUM(amount) FROM orders"


def test_a_mixed_namespace_exports_both_sql_and_graph_files() -> None:
    sql = ossie.load(_export("ossie")["content"])
    native = json.loads(_export("coa-native")["content"])
    assert sql["datasets"]
    assert len(native["documents"]) > 1
    assert any(document["kind"] == "metric" for document in native["documents"])
    assert any(document["kind"] == "segment" for document in native["documents"])
