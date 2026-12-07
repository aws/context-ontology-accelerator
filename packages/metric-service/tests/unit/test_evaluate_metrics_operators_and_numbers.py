# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Filter operators, exact numbers, declared errors, warm invocations."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import governed_store
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_handler import CELLS, PG_ITEM, ROUTE, _Executor, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


def _governed() -> None:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [{"name": "customer_id", "datatype": "string"}, {"name": "credit", "datatype": "decimal"}],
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
                {"name": "amount", "datatype": "decimal", "filterable": True},
                {"name": "secret", "datatype": "string"},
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
        "N1",
        {
            "name": "credit_at_least",
            "scope": {"dataset": "customers"},
            "parameters": [{"name": "floor", "type": "number"}],
            "body": {"sql": {"predicate": "credit >= :floor"}},
        },
    )
    catalog.create_metric(
        "N1",
        {
            "name": "revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "allowedFilters": ["orders.amount"],
        },
        "P",
    )


def _handle(
    body: str | dict[str, Any],
    *,
    namespace: str = "N1",
    sources: Any = None,
    executor: Any = None,
) -> tuple[dict[str, Any], Any, Any]:
    from coa_metrics.api import evaluate_metrics

    executor = executor or _Executor([CELLS])
    text = body if isinstance(body, str) else json.dumps(body)
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": namespace}, "body": text}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=sources or _Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    return response, json.loads(response["body"]), executor


_SYMBOLS = {"eq": "=", "ne": "(<>|!=)", "gt": ">", "lt": "<", "gte": ">=", "lte": "<="}


@pytest.mark.parametrize("op", sorted(_SYMBOLS))
def test_every_smithy_filter_operator_is_admitted_and_compiled(op: str) -> None:
    _governed()
    body = {"entity": "customer", "metrics": ["revenue"], "filters": [{"field": "orders.amount", "op": op, "value": 5}]}
    response, answer, executor = _handle(body)
    assert (response["statusCode"], answer["status"], answer["answerExecutions"]) == (200, "ok", 1)
    [(sql, _, _)] = executor.calls
    assert re.search(rf"\.amount {_SYMBOLS[op]} 5\b", sql), sql


def test_the_published_refusal_example_returns_its_documented_code() -> None:
    _governed()
    body = {
        "entity": "customer",
        "metrics": ["revenue"],
        "filters": [{"field": "orders.secret", "op": "eq", "value": "x"}],
    }
    _, answer, executor = _handle(body)
    assert (answer["status"], answer["code"], answer["answerExecutions"]) == ("refused", "undeclared_filter", 0)
    assert executor.calls == []


def test_a_large_decimal_parameter_is_bound_exactly() -> None:
    _governed()
    text = (
        '{"entity": "customer", "metrics": ["revenue"], '
        '"segments": [{"segment": "credit_at_least", "params": {"floor": 12345678901234567.89}}]}'
    )
    _, answer, executor = _handle(text)
    assert answer["status"] == "ok"
    [(sql, _, _)] = executor.calls
    assert "12345678901234567.89" in sql and "12345678901234568" not in sql


def test_a_count_beyond_javascript_precision_is_a_string() -> None:
    _governed()
    big = 2**53 + 1
    body = {"entity": "customer", "segments": [{"segment": "credit_at_least", "params": {"floor": 1}}], "read": "count"}
    _, answer, _ = _handle(body, executor=_Executor([{"member_count": big}]))
    assert answer["status"] == "ok" and answer["value"] == str(big)
    small = _handle(body, executor=_Executor([{"member_count": 4}]))[1]
    assert small["value"] == 4


class _Down(_Sources):
    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        raise RuntimeError("ddb down at 10.0.0.9")


def test_a_registry_outage_is_503_without_internal_text() -> None:
    _governed()
    response, body, executor = _handle({"entity": "customer", "metrics": ["revenue"]}, sources=_Down({}))
    assert response["statusCode"] == 503 and body["message"] and "10.0.0.9" not in body["message"]
    assert executor.calls == []


def test_a_store_outage_is_503() -> None:
    def down(_: str) -> dict[str, Any]:
        raise RuntimeError("neptune unreachable")

    with patch("coa_metrics.neptune_client._sparql_query", down):
        response, body, _ = _handle({"entity": "customer", "metrics": ["revenue"]})
    assert response["statusCode"] == 503 and "unreachable" not in body["message"]


def test_an_unknown_namespace_is_404_and_an_empty_one_400() -> None:
    _governed()
    unknown, body, _ = _handle({"entity": "customer", "metrics": ["revenue"]}, namespace="N2")
    assert unknown["statusCode"] == 404 and body["message"]
    empty, _, _ = _handle({"entity": "customer", "metrics": ["revenue"]}, namespace="")
    assert empty["statusCode"] == 400


class _LoopBound(_Executor):
    """Like a pooled async driver: the connection belongs to the event loop that first opened it."""

    loop: asyncio.AbstractEventLoop | None = None

    async def execute(self, sql: str, *, namespace: str, data_source_id: str = "", **kw: Any) -> QueryResult:
        running = asyncio.get_running_loop()
        if self.loop is not None and self.loop is not running:
            raise RuntimeError("attached to a different loop")
        self.loop = running
        return await super().execute(sql, namespace=namespace, data_source_id=data_source_id, **kw)


def test_a_warm_invocation_reuses_the_executor_on_the_same_loop() -> None:
    _governed()
    executor = _LoopBound([CELLS])
    first = _handle({"entity": "customer", "metrics": ["revenue"]}, executor=executor)[1]
    second = _handle({"entity": "customer", "metrics": ["revenue"]}, executor=executor)[1]
    assert (first["status"], second["status"]) == ("ok", "ok") and len(executor.calls) == 2
