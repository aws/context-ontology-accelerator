# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On the SQL route, through the handler on PostgreSQL: "revenue by channel last quarter" for buyers.

F-T (the F-M orders re-dated with a channel, each at 12:00 Europe/London): O1 C1 web 100.00 2026-08-10; O2 C1 store
50.00 2026-09-05; O3 C2 web 30.00 2025-08-20; O4 C3 store 20.00 2025-07-15; O5 C2 web, no amount, 2026-07-02; O6 C3
phone 10.00 2026-08-01. With reference 2026-10-19 Europe/London, last quarter is July to September 2026: phone
10.00, store 50.00, web 100.00, in channel order, from ONE statement in which the time range filters the facts
before grouping and the segment stays a semi-join. Runs where ``COA_TEST_POSTGRES_DSN`` is set (the gate sets it).
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path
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

from .test_evaluate_metrics_handler import PG_ITEM, ROUTE, _Sources

asyncpg = pytest.importorskip("asyncpg")
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.usefixtures("neptune"),
    pytest.mark.skipif("COA_TEST_POSTGRES_DSN" not in os.environ, reason="needs a local Postgres"),
]

ORDERS = [
    ("O1", "C1", "web", "100.00", "2026-08-10 12:00"),
    ("O2", "C1", "store", "50.00", "2026-09-05 12:00"),
    ("O3", "C2", "web", "30.00", "2025-08-20 12:00"),
    ("O4", "C3", "store", "20.00", "2025-07-15 12:00"),
    ("O5", "C2", "web", None, "2026-07-02 12:00"),
    ("O6", "C3", "phone", "10.00", "2026-08-01 12:00"),
]
LONDON = "'Europe/London'"
QUESTION = {
    "entity": "customer",
    "segments": [{"segment": "buyers"}],
    "metrics": ["revenue"],
    "groupBy": [{"field": "orders.channel"}],
    "timeRange": {"period": "last_quarter", "reference": "2026-10-19T12:00:00+01:00"},
}


def _dsn() -> dict[str, Any]:
    parts = dict(p.split("=", 1) for p in os.environ["COA_TEST_POSTGRES_DSN"].split())
    password = Path(parts["passfile"]).read_text().strip().split(":")[-1] if "passfile" in parts else None
    return {
        "host": parts["host"],
        "port": int(parts["port"]),
        "user": parts["user"],
        "database": parts["dbname"],
        "password": password,
    }


class _Postgres:
    """Runs each submitted statement on a throwaway schema holding F-T."""

    def __init__(self, schema: str) -> None:
        self.schema = schema
        self.statements: list[str] = []

    async def setup(self, conn: Any) -> None:
        s = self.schema
        await conn.execute(
            f'CREATE SCHEMA "{s}"; CREATE TABLE "{s}".customers (customer_id text PRIMARY KEY);'
            f' CREATE TABLE "{s}".orders (order_id text PRIMARY KEY, customer_id text, channel text,'
            " amount numeric(12, 2), order_ts timestamptz)"
        )
        await conn.executemany(f'INSERT INTO "{s}".customers VALUES ($1)', [("C1",), ("C2",), ("C3",)])
        await conn.execute("SET TIME ZONE 'Europe/London'")
        await conn.executemany(
            f'INSERT INTO "{s}".orders VALUES ($1, $2, $3, $4::numeric, $5::text::timestamp AT TIME ZONE {LONDON})',
            ORDERS,
        )

    async def execute(self, sql: str, **_: Any) -> QueryResult:
        self.statements.append(sql)
        conn = await asyncpg.connect(**_dsn())
        try:
            rows = [dict(r) for r in await conn.fetch(sql)]
        finally:
            await conn.close()
        return QueryResult(rows=rows, columns=list(rows[0]) if rows else [], row_count=len(rows), truncated=False)


def _catalog(schema: str) -> None:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    customers = [{"name": "customer_id", "datatype": "string"}]
    orders = [
        {"name": "order_id", "datatype": "string"},
        {"name": "customer_id", "datatype": "string"},
        {"name": "channel", "datatype": "string", "dimension": True},
        {"name": "amount", "datatype": "decimal"},
        {"name": "order_ts", "datatype": "dateTimeStamp", "dimension": {"isTime": True, "grains": ["DAY", "MONTH"]}},
    ]
    for name, key, fields in (("customers", "customer_id", customers), ("orders", "order_id", orders)):
        source = {"dataSourceId": "S1", "table": f"{schema}.{name}"}
        catalog.create_dataset("N1", {"name": name, "source": source, "primaryKey": [key], "fields": fields})
    join = {"from": "orders", "to": "customers", "cardinality": "MANY_TO_ONE"}
    catalog.create_relationship(
        "N1", {"name": "o2c", **join, "fromColumns": ["customer_id"], "toColumns": ["customer_id"]}
    )
    identity = {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}
    catalog.create_entity("N1", {"name": "customer", "identity": identity})
    catalog.create_segment(
        "N1", {"name": "buyers", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "order_id <> ''"}}}
    )
    metric = {
        "name": "revenue",
        "dataset": "orders",
        "measure": {"agg": "SUM", "field": "orders.amount"},
        "allowedDimensions": ["orders.channel"],
        "timeDimension": "orders.order_ts",
        "timezone": "Europe/London",
    }
    catalog.create_metric("N1", metric, "P")


@pytest.fixture
def postgres() -> Any:
    engine = _Postgres(f"revenue_by_channel_{uuid.uuid4().hex[:8]}")

    async def run(step: str) -> None:
        conn = await asyncpg.connect(**_dsn())
        try:
            await (
                engine.setup(conn) if step == "up" else conn.execute(f'DROP SCHEMA IF EXISTS "{engine.schema}" CASCADE')
            )
        finally:
            await conn.close()

    asyncio.run(run("up"))
    yield engine
    asyncio.run(run("down"))


def _ask(engine: _Postgres) -> dict[str, Any]:
    _catalog(engine.schema)
    event = {
        "httpMethod": "POST",
        "resource": ROUTE,
        "pathParameters": {"namespaceId": "N1"},
        "body": json.dumps(QUESTION),
    }
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=engine),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    assert response["statusCode"] == 200
    return json.loads(response["body"])


def test_revenue_by_channel_last_quarter_is_phone_store_web(postgres: _Postgres) -> None:
    body = _ask(postgres)
    assert (body["status"], body["answerExecutions"]) == ("ok", 1), body
    assert body["groups"] == [
        {"key": "phone", "value": "10.00"},
        {"key": "store", "value": "50.00"},
        {"key": "web", "value": "100.00"},
    ]
    assert body["resolvedRange"]["start"].startswith("2026-07-01") and body["resolvedRange"]["end"].startswith(
        "2026-10-01"
    )


def test_one_statement_filters_the_facts_by_time_before_grouping_with_the_segment_a_semi_join(
    postgres: _Postgres,
) -> None:
    _ask(postgres)
    [sql] = postgres.statements
    where, group = sql.index("WHERE"), sql.index("GROUP BY")
    assert "order_ts" in sql[where:group] and "EXISTS (" in sql[where:group], sql
    assert sql.count("SELECT") == 2 and " JOIN " not in sql, sql  # one statement, no join to the segment's rows
    assert "EXISTS (SELECT 1 FROM" in sql and "s0.customer_id = f.customer_id" in sql, sql  # a semi-join on the key
