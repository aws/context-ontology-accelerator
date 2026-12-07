# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A metric definition over a table or column the caller's data grant denies is read with its definition withheld.

The metric is still listed by name; its SQL, fragment and source table are withheld as for a caller without
``viewSource``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics.api import create_metric
from coa_metrics.data_grant import definition_readable

from . import golden_compat as gc
from . import h2_recorder as h2

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

ONE = "/namespaces/{namespaceId}/metrics/{name}"
SOURCE = gc.SQL_SOURCE["sourceId"]
RAW = {
    "name": "pay_total",
    "description": "Total pay",
    "dataSourceId": SOURCE,
    "sourceTable": "payroll",
    "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT SUM(salary) FROM payroll"}]},
}
SEEN = {
    **RAW,
    "name": "order_total",
    "sourceTable": "orders",
    "ontologyConcepts": ["urn:coa:test:Order"],
    "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT SUM(amount) FROM orders"}]},
}
FRAGMENT = {
    "name": "paid_staff",
    "description": "Staff paid in a band",
    "dataSourceId": SOURCE,
    "sourceTable": "payroll",
    "fragment": {
        "memberKey": "p.staff_id",
        "filters": [{"column": "p.band", "op": "EQ", "param": "band"}],
        "parameters": [{"name": "band", "type": "ENUM", "allowedValues": ["A", "B"]}],
    },
}


RESTRICTED = [{"tableAllowlist": ["orders"]}, {"columnDenylist": {"payroll": ["band"]}}]
RESTRICTIONS = pytest.mark.parametrize("restriction", RESTRICTED, ids=["table-allowlist", "column-denylist"])


@pytest.fixture
def world() -> Iterator[None]:
    quiet = {"_get_opensearch": MagicMock(), "_get_eventbridge": MagicMock()}
    with h2.built("sql-demo-mixed"), patch.multiple(create_metric, **quiet), h2.grant_row():
        for body in (RAW, SEEN, FRAGMENT):
            created = h2._send("POST", h2.METRICS, body)
            assert created["status"] == 201, created
        yield


@RESTRICTIONS
def test_a_definition_over_a_denied_table_or_column_is_withheld_on_every_read(world: None, restriction: Any) -> None:
    with h2.grant_row(**restriction):
        reads = {
            "get": h2._send("GET", ONE, name="pay_total"),
            "get-model": h2._send("GET", ONE, name="pay_total", query={"view": "models"}),
            "get-fragment": h2._send("GET", ONE, name="paid_staff", query={"view": "models"}),
            "list": h2._send("GET", h2.METRICS),
            "list-model": h2._send("GET", h2.METRICS, query={"view": "models"}),
        }
        seen = h2._send("GET", ONE, name="order_total")
    for read, answer in reads.items():
        assert answer["status"] == 200, (read, answer)
        text = json.dumps(answer["body"])
        assert "payroll" not in text and "salary" not in text, (read, answer)
    names = {m["name"] for m in reads["list"]["body"]["metrics"]} | {
        m["name"] for m in reads["list-model"]["body"]["models"]
    }
    assert {"pay_total", "order_total"} <= names
    assert seen["body"]["metric"]["sourceTable"] == "orders" and "amount" in json.dumps(seen["body"])


EXPORT = "/namespaces/{namespaceId}/export-metrics"
WHOLE_MODEL = ["ossie", "coa-native", "governed-documents"]


def _export(document_format: str, **rights: str) -> dict[str, Any]:
    query = {
        "documentFormat": document_format,
        **({"dataSourceId": SOURCE} if document_format == WHOLE_MODEL[2] else {}),
    }
    return h2._send("GET", EXPORT, query=query, authorizer=rights)


def test_constant_sql_is_readable_and_exported_only_with_its_declared_table(world: None) -> None:
    sql = "SELECT 1 AS baseline"
    metric = {**SEEN, "name": "baseline", "expression": {"dialects": [{"dialect": "TRINO", "expression": sql}]}}
    assert h2._send("POST", h2.METRICS, metric)["status"] == 201
    for table in ("orders", "payroll"):
        with h2.grant_row(tableAllowlist=[table]):
            read = h2._send("GET", ONE, name="baseline")
            exported = _export("metric-records")
        assert read["status"] == exported["status"] == 200
        for body in (json.dumps(read["body"]), exported["body"]["content"]):
            assert (sql in body) == (table == "orders")


@pytest.mark.parametrize(
    "entry",
    [{"dialect": "TRINO", "expression": sql} for sql in ("SELECT (", "unparsed", "SELECT 1; SELECT * FROM payroll")]
    + [None, {"dialect": None, "expression": "SELECT 1"}, {"dialect": "TRINO", "expression": ["SELECT 1"]}],
)
def test_unreadable_statement_is_withheld_even_when_the_declared_source_is_allowed(entry: Any) -> None:
    shape = {**SEEN, "expression": {"dialects": [entry]}}
    assert not definition_readable(shape, {"tableAllowlist": ["orders"]})


EXPORTS: dict[str, tuple[Any, Any]] = {
    "osi": (lambda: h2._send("GET", "/namespaces/{namespaceId}/export-osi"), lambda body: json.dumps(body)),
    "metric-records": (lambda: _export("metric-records"), lambda body: body["content"]),
}


@pytest.mark.parametrize("export", EXPORTS)
@RESTRICTIONS
def test_an_export_withholds_a_definition_over_a_denied_table_or_column(
    world: None, restriction: Any, export: str
) -> None:
    send, text_of = EXPORTS[export]
    with h2.grant_row(**restriction):
        exported = send()
    assert exported["status"] == 200, exported
    text = text_of(exported["body"])
    assert "payroll" not in text and "salary" not in text, text
    assert "pay_total" in text and "FROM orders" in text


@pytest.mark.parametrize("document_format", WHOLE_MODEL)
def test_a_whole_model_export_is_refused_to_a_caller_whose_data_grant_restricts(
    world: None, document_format: str
) -> None:
    with h2.grant_row(tableAllowlist=["orders"]):
        exported = _export(document_format)
    assert exported["status"] == 403, exported
    assert "payroll" not in json.dumps(exported["body"])


def test_an_export_without_view_ontology_withholds_ontology(world: None) -> None:
    rights = {"canViewSource": "true", "canViewOntology": "false"}
    records = _export("metric-records", **rights)
    assert records["status"] == 200 and "ontologyConcepts" not in records["body"]["content"], records
    for document_format in WHOLE_MODEL:
        assert _export(document_format, **rights)["status"] == 403, document_format
    assert _export("ossie", canViewSource="true", canViewOntology="true")["status"] == 200
