# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every import of a sqlStatement metric holds the SQL contract CreateMetric and OSI import hold.

The statement is read-only, one SELECT, executable as Tier 1 runs it, and at most 10,000 characters. The governed
imports are all or nothing, so a statement outside the contract refuses the import with a 400
``unsupported_syntax`` that names the metric, and nothing is written. Stored metrics are not re-checked.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_metrics.governed_store import NeptuneEnvelopeStore

from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

SOURCE = {"sourceId": "S1", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA", "status": "COMPLETED"}
GOOD = "SELECT SUM(amount) FROM orders"
BAD = {
    "dml": "DELETE FROM orders",
    "two-statements": "SELECT SUM(amount) FROM orders; SELECT 1",
    "not-a-select": "WITH x AS (SELECT 1) INSERT INTO orders SELECT * FROM x",
    "too-long": "SELECT SUM(amount) FROM orders WHERE note <> '" + "x" * 10_000 + "'",
}


def _send(method: str, route: str, body: object = None, query: dict[str, str] | None = None) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": "/namespaces/{namespaceId}" + route,
        "pathParameters": {"namespaceId": "N1"},
        "queryStringParameters": query,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": SOURCE})):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _documents(sql: str, name: str = "revenue") -> list[dict[str, Any]]:
    statement = {"dialects": {"TRINO": sql}, "sourceTable": "orders", "dataSourceId": "S1"}
    return [{"kind": "metric", "key": "", "document": {"name": name, "measure": {"sqlStatement": statement}}}]


def _governed(sql: str) -> tuple[int, Any]:
    return _send(
        "POST",
        "/import-metrics?documentFormat=governed-documents",
        {"dataSourceId": "S1", "documents": _documents(sql), "loss": []},
    )


def _native(sql: str) -> tuple[int, Any]:
    content = {
        "format": "coa-native-governed-model",
        "schema": "urn:coa:schema:governed-model:1",
        "formatVersion": 1,
        "name": "N1",
        "documents": _documents(sql),
        "loss": [],
    }
    return _send("POST", "/import-metrics?documentFormat=coa-native", {"content": json.dumps(content)})


def _ossie(sql: str) -> tuple[int, Any]:
    """An Ossie file as the Ossie export writes a sqlStatement metric, then the same metric under a new name and id."""
    assert _governed(GOOD)[0] == 200
    status, exported = _send("GET", "/export-metrics?documentFormat=ossie")
    assert status == 200, exported
    doc = json.loads(exported["content"])
    for entry in doc["custom_extensions"]:
        data = json.loads(entry["data"])
        for metric in data.get("metrics", []):
            metric.update(metricId="01ARZ3NDEKTSV4RRFFQ69G5FAV", name="revenue_copy")
            metric["measure"]["sqlStatement"]["dialects"] = {"TRINO": sql}
        entry["data"] = json.dumps(data)
    return _send("POST", "/import-metrics?documentFormat=ossie", {"content": json.dumps(doc), "dataSourceId": "S1"})


def _stored() -> str:
    return repr(NeptuneEnvelopeStore(["N1"]).snapshot())


ROUTES = {"governed-model": _governed, "coa-native": _native}


@pytest.mark.parametrize("case", list(BAD))
@pytest.mark.parametrize("route", list(ROUTES))
def test_a_statement_outside_the_contract_refuses_the_import(route: str, case: str) -> None:
    before = _stored()
    status, answer = ROUTES[route](BAD[case])
    assert (status, answer.get("code")) == (400, "unsupported_syntax"), answer
    assert "revenue" in answer["message"]
    assert _stored() == before


@pytest.mark.parametrize("route", list(ROUTES))
def test_a_statement_inside_the_contract_imports(route: str) -> None:
    before = _stored()
    status, answer = ROUTES[route](GOOD)
    if route == "coa-native":
        assert (status, answer.get("code")) == (400, "sql_in_coa_native"), answer
        assert _stored() == before
    else:
        assert status == 200, answer


@pytest.mark.parametrize("case", list(BAD))
def test_an_ossie_file_with_a_statement_outside_the_contract_is_refused(case: str) -> None:
    status, answer = _ossie(BAD[case])
    assert (status, answer.get("code")) == (400, "unsupported_syntax"), answer
    assert "revenue_copy" in answer["message"]


def test_an_ossie_file_with_a_statement_inside_the_contract_imports() -> None:
    status, answer = _ossie(GOOD)
    assert status == 200, answer


def test_validation_says_the_import_would_be_refused() -> None:
    body = {"dataSourceId": "S1", "documents": _documents(BAD["dml"]), "loss": []}
    status, answer = _send("POST", "/import-metrics?documentFormat=governed-documents&dryRun=true", body)
    assert (status, answer["valid"], answer.get("code")) == (200, False, "unsupported_syntax"), answer
