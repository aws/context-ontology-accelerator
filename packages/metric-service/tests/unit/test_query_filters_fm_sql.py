# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On the SQL route, query-time filters on F-M narrow the facts, through the handler, to the exact values.

F-M (MEASURES §2, the graph tests' ``measure_support.BASE``): customers C1 West, C2 East, C3 West; orders O1 (C1,
P1, 100.00), O2 (C1, P2, 50.00), O3 (C2, P1, 30.00), O4 (C3, P3, 20.00), O5 (C2, P2, no amount); interests: C1 jazz
twice and soccer once, C2 jazz. ``orders.product`` and ``customers.region`` are declared filterable. For buyers
(C1, C2, C3), SUM(amount) with product = P1 is 130.00 (O1 + O3) and with region = West 170.00 (O1, O2, O4, region
reached many-to-one); jazz with region = West is 150.00. The graph half runs on the same data in
packages/metric-graph/tests/unit/test_measure_filters.py.

The in-memory engine sums exactly (a Decimal SUM in place of SQLite's float one) and returns string cells with
engine column types, as Athena does, so the handler's exact typed-cell path decodes them.
"""

from __future__ import annotations

import json
import re
import sqlite3
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .refusal_words import ANY_REASON
from .test_evaluate_metrics_handler import PG_ITEM, ROUTE, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

CUSTOMERS = [("C1", "West"), ("C2", "East"), ("C3", "West")]
ORDERS = [
    ("O1", "C1", "P1", "100.00"),
    ("O2", "C1", "P2", "50.00"),
    ("O3", "C2", "P1", "30.00"),
    ("O4", "C3", "P3", "20.00"),
    ("O5", "C2", "P2", None),
]
INTERESTS = [("C1", "jazz", "0.9"), ("C1", "jazz", "0.6"), ("C2", "jazz", "0.8"), ("C1", "soccer", "0.5")]
TYPES = {"sum_value": "decimal(18,2)", "value_count": "bigint", "row_count": "bigint", "fact_count": "bigint"}


class _ExactSum:
    def __init__(self) -> None:
        self.total: Decimal | None = None

    def step(self, value: Any) -> None:
        if value is not None:
            self.total = (self.total or Decimal(0)) + Decimal(str(value))

    def finalize(self) -> str | None:
        return None if self.total is None else str(self.total)


class _FmEngine:
    """F-M in SQLite with an exact SUM; cells come back as strings with engine types."""

    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.create_aggregate("SUM", 1, _ExactSum)  # type: ignore[arg-type]
        self.db.execute("CREATE TABLE customers (customer_id TEXT PRIMARY KEY, region TEXT)")
        self.db.execute("CREATE TABLE orders (order_id TEXT PRIMARY KEY, customer_id TEXT, product TEXT, amount TEXT)")
        self.db.execute("CREATE TABLE interests (customer_id TEXT, topic TEXT, score TEXT)")
        self.db.executemany("INSERT INTO customers VALUES (?, ?)", CUSTOMERS)
        self.db.executemany("INSERT INTO orders VALUES (?, ?, ?, ?)", ORDERS)
        self.db.executemany("INSERT INTO interests VALUES (?, ?, ?)", INTERESTS)
        self.statements: list[str] = []

    async def execute(self, sql: str, **_: Any) -> QueryResult:
        self.statements.append(sql)
        cursor = self.db.execute(re.sub(r"\bTRUE\b", "1", sql))
        columns = [c[0] for c in cursor.description]
        rows = [{c: None if v is None else str(v) for c, v in zip(columns, r, strict=True)} for r in cursor.fetchall()]
        types = {c: TYPES.get(c, "varchar") for c in columns}
        return QueryResult(rows=rows, columns=columns, row_count=len(rows), truncated=False, column_types=types)


def _fm() -> None:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    datasets = {
        "customers": ("customer_id", [("customer_id", "string", False), ("region", "string", True)]),
        "orders": (
            "order_id",
            [("order_id", "string", False), ("customer_id", "string", False), ("product", "string", True)]
            + [("amount", "decimal", False)],
        ),
        "interests": ("topic", [("customer_id", "string", False), ("topic", "string", False)]),
    }
    for name, (key, fields) in datasets.items():
        declared = [
            {"name": f, "datatype": t} | ({"filterable": True} if filterable else {}) for f, t, filterable in fields
        ]
        source = {"dataSourceId": "S1", "table": name}
        catalog.create_dataset("N1", {"name": name, "source": source, "primaryKey": [key], "fields": declared})
    for child in ("orders", "interests"):
        join = {"from": child, "to": "customers", "cardinality": "MANY_TO_ONE"}
        rel = {"name": f"{child}_to_customers", **join, "fromColumns": ["customer_id"], "toColumns": ["customer_id"]}
        catalog.create_relationship("N1", rel)
    identity = {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}
    catalog.create_entity("N1", {"name": "customer", "identity": identity})
    catalog.create_segment(
        "N1", {"name": "buyers", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "order_id <> ''"}}}
    )
    catalog.create_segment(
        "N1", {"name": "jazz", "scope": {"dataset": "interests"}, "body": {"sql": {"predicate": "topic = 'jazz'"}}}
    )
    metric = {"name": "sum_amount", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}
    catalog.create_metric("N1", metric, "P")


def _sum(segment: str, *filters: tuple[str, str]) -> tuple[dict[str, Any], _FmEngine]:
    _fm()
    engine = _FmEngine()
    call = {
        "entity": "customer",
        "segments": [{"segment": segment}],
        "metrics": ["sum_amount"],
        "filters": [{"dimension": d, "operator": "equals", "values": [v]} for d, v in filters],
    }
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=engine),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    assert response["statusCode"] == 200
    return json.loads(response["body"]), engine


@pytest.mark.parametrize(
    ("segment", "filters", "value"),
    [
        ("buyers", (), "200.00"),
        ("buyers", (("orders.product", "P1"),), "130.00"),
        ("buyers", (("customers.region", "West"),), "170.00"),
        ("jazz", (("customers.region", "West"),), "150.00"),
        ("buyers", (("customers.region", "West"), ("orders.product", "P1")), "100.00"),
    ],
)
def test_a_query_time_filter_narrows_the_facts_to_the_exact_sum(
    segment: str, filters: tuple[tuple[str, str], ...], value: str
) -> None:
    body, engine = _sum(segment, *filters)
    assert (body["status"], body["value"], body["answerExecutions"], len(engine.statements)) == ("ok", value, 1, 1), (
        body
    )


def test_the_filter_values_reach_the_statement_as_typed_literals() -> None:
    _, engine = _sum("jazz", ("customers.region", "West"))
    [sql] = engine.statements
    assert "region = 'West'" in sql and "EXISTS (" in sql, sql


def test_a_field_not_declared_filterable_is_refused_with_nothing_run() -> None:
    body, engine = _sum("buyers", ("orders.amount", "30.00"))
    assert (body, engine.statements) == (
        {"status": "refused", "code": "undeclared_filter", "message": ANY_REASON, "answerExecutions": 0},
        [],
    )
