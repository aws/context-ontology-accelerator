# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EvaluateMetrics: Smithy-validated request -> governed store -> Tier 1 binding -> one execution.

The governed catalog lives in a local SPARQL engine (``FakeNeptune``); data sources are main's registered items;
the executor records each statement and returns the rows a SUM read decodes. Nothing reaches the cloud.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_control_plane_server.models.evaluate_metrics_response_content import EvaluateMetricsResponseContent
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics, metric_api_handler
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

ROUTE = "/namespaces/{namespaceId}/evaluate-metrics"
PG_ITEM = {
    "sourceId": "S1",
    "sourceSubType": "JDBC_DATABASE",
    "queryEngine": "JDBC",
    "configuration": json.dumps({"engine": "postgresql"}),
}
SUM_REVENUE_SQL = (
    "SELECT SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
    " COUNT(DISTINCT f.order_id) AS fact_count\nFROM orders f\n"
    "WHERE EXISTS (SELECT 1 FROM customers s0 WHERE s0.customer_id = f.customer_id AND s0.is_test = FALSE)"
)


class _Sources:
    def __init__(self, items: dict[str, dict[str, Any]]) -> None:
        self.items, self.asked = items, []

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        self.asked.append((namespace, data_source_id))
        return self.items.get(data_source_id, {})

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return await self.get_source(namespace, data_source_id)

    async def namespace_exists(self, namespace: str) -> bool | None:
        return namespace == "N1"

    async def get_graph_cluster_claim(self, claim_pk: str) -> dict[str, Any]:
        """The claim row graph-verify wrote: held by the namespace of the source that notes it."""
        holders = [item["namespaceId"] for item in self.items.values() if item.get("graphClusterClaim") == claim_pk]
        return {"PK": claim_pk, "SK": "CLAIM", "namespaceId": holders[0]} if holders else {}


class _Executor:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.calls = rows, []

    async def execute(self, sql: str, *, namespace: str, data_source_id: str = "", **_: Any) -> QueryResult:
        self.calls.append((sql, namespace, data_source_id))
        return QueryResult(
            rows=self.rows, columns=list(self.rows[0]) if self.rows else [], row_count=len(self.rows), truncated=False
        )


def _governed() -> None:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [{"name": "customer_id", "datatype": "string"}, {"name": "is_test", "datatype": "boolean"}],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "customer_id", "datatype": "string"},
                {"name": "amount", "datatype": "decimal"},
            ],
        },
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "orders_to_customers",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["customer_id"],
            "toColumns": ["customer_id"],
        },
    )
    catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )
    catalog.create_segment(
        "N1", {"name": "real", "scope": {"dataset": "customers"}, "body": {"sql": {"predicate": "is_test = FALSE"}}}
    )
    catalog.create_metric(
        "N1", {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )


CELLS = {"sum_value": Decimal("180.00"), "value_count": 3, "row_count": 4, "fact_count": 4}
CALL = {"entity": "customer", "segments": [{"segment": "real"}], "metrics": ["revenue"]}


def _event(body: object) -> dict[str, Any]:
    text = body if isinstance(body, str) else json.dumps(body)
    return {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": text}


def _call(body: object, sources: _Sources | None = None, rows: list[dict[str, Any]] | None = None, route: bool = False):
    executor = _Executor([CELLS] if rows is None else rows)
    sources = sources or _Sources({"S1": PG_ITEM})
    firewall = SQLFirewall(cedar_authorizer=NullCedarAuthorizer())
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=sources),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=firewall),
    ):
        handle = metric_api_handler.handler if route else evaluate_metrics.handler
        response = handle(_event(body), None)
    return response, json.loads(response["body"]), executor, sources


def test_one_call_is_answered_through_the_seam_with_one_execution() -> None:
    _governed()
    response, body, executor, sources = _call(CALL)
    assert response["statusCode"] == 200
    assert body == {
        "status": "ok",
        "value": "180.00",
        "answerExecutions": 1,
        "columns": [{"name": "revenue", "role": "measure", "datatype": "decimal"}],
        "rows": [["180.00"]],
        "query": SUM_REVENUE_SQL,
    }
    EvaluateMetricsResponseContent.model_validate(body)
    [(sql, namespace, source_id)] = executor.calls
    assert (namespace, source_id) == ("N1", "S1") and "FROM orders" in sql and "is_test" in sql
    assert ("N1", "S1") in sources.asked


def test_the_metric_api_routes_evaluate_metrics_not_create() -> None:
    _governed()
    response, body, executor, _ = _call(CALL, route=True)
    assert (response["statusCode"], body["status"], len(executor.calls)) == (200, "ok", 1)


@pytest.mark.parametrize(
    "body",
    [
        "{not json",
        {"metrics": ["revenue"]},
        {**CALL, "groupBy": [{"field": "customers.customer_id", "grain": "FORTNIGHT"}]},
    ],
)
def test_a_body_outside_the_smithy_model_is_400_and_never_executes(body: object) -> None:
    _governed()
    response, _, executor, _ = _call(body)
    assert response["statusCode"] == 400 and executor.calls == []


@pytest.mark.parametrize(
    ("body", "code"),
    [({**CALL, "bogus": 1}, "undeclared_field"), ({**CALL, "metrics": ["no_such_metric"]}, None)],
)
def test_a_call_the_seam_refuses_is_a_typed_200_with_no_execution(body: dict[str, Any], code: str | None) -> None:
    _governed()
    response, answer, executor, _ = _call(body)
    assert response["statusCode"] == 200 and answer["status"] == "refused" and answer["answerExecutions"] == 0
    assert code is None or answer["code"] == code
    EvaluateMetricsResponseContent.model_validate(answer)
    assert executor.calls == []


def test_a_source_main_executes_on_an_unmapped_engine_is_refused_unsupported_kind() -> None:
    _governed()
    sqlserver = {**PG_ITEM, "configuration": json.dumps({"engine": "SQLSERVER"})}
    _, answer, executor, _ = _call(CALL, sources=_Sources({"S1": sqlserver}))
    assert (answer["status"], answer["code"], answer["answerExecutions"]) == ("refused", "unsupported_kind", 0)
    assert executor.calls == []
