# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EvaluateMetrics runs its compiled SQL only within the caller's table and column grant.

A grant's ``tableAllowlist`` and ``columnDenylist`` are enforced at query execution by the SQL firewall, as serve's
Tier 1 applies them. So a caller whose grant on the namespace allows only ``customers``, or denies
``orders.amount``, gets a refusal with no execution for a metric over ``orders.amount``, on the metric read and on
the members read alike. A caller with no restriction gets the answer as before, and a grant whose restriction cannot
be read fails closed: the SQL is not run.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from coa_common import metric_grant_read
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.base import QueryResult

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

NS = "N1"
SOURCE = Source(data_source_id="S1", language="sql", dialect="POSTGRESQL")
CALLER = {"sub": "u-1", "userId": "analyst@example.test"}
REVENUE = {"entity": "customer", "metrics": ["revenue"]}
MEMBERS = {
    "entity": "customer",
    "read": "members",
    "maxMembers": 10,
    "filters": [{"field": "customers.region", "op": "eq", "value": "west"}],
}


def _catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source(NS, SOURCE)
    catalog.create_dataset(
        NS,
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [
                {"name": "customer_id", "datatype": "string"},
                {"name": "region", "datatype": "string", "dimension": True, "filterable": True},
            ],
        },
    )
    catalog.create_dataset(
        NS,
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
        NS,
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
        NS,
        {
            "name": "customer",
            "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]},
            "dimensions": ["customers.region"],
        },
    )
    catalog.create_metric(
        NS, {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    return catalog


class _Executor:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, sql: str, **_: Any) -> QueryResult:
        self.statements.append(sql)
        if "SUM(" not in sql.upper():
            return QueryResult(rows=[{"customer_id": "c1"}], columns=["customer_id"], row_count=1, truncated=False)
        row = {"sum_value": Decimal("180.00"), "value_count": 2, "row_count": 2, "fact_count": 2}
        return QueryResult(rows=[row], columns=list(row), row_count=1, truncated=False)


class _Grants:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items = items

    def query_all(self, params: Any) -> list[dict[str, Any]]:
        return [i for i in self.items if i["principalKey"] == params.expression_values[":pk"]]


def _grant(**restrictions: Any) -> list[dict[str, Any]]:
    return [{"principalKey": "User::u-1", "resourceId": NS, "role": "data-analyst", **restrictions}]


def _call(body: dict[str, Any], grants: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> tuple[dict, list]:
    status, answer, statements = _respond(body, _Grants(grants), monkeypatch)
    assert status == 200, answer
    return answer, statements


def _respond(body: dict[str, Any], dao: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[int, dict, list]:
    monkeypatch.setenv("RRM_TABLE_NAME", "grants")
    catalog, executor = _catalog(), _Executor()

    async def namespace_catalog(*_: Any, **__: Any) -> Catalog:
        return catalog

    async def answering_source(*_: Any) -> Source:
        return SOURCE

    event = {
        "pathParameters": {"namespaceId": NS},
        "body": json.dumps(body),
        "requestContext": {"authorizer": CALLER},
    }
    with (
        patch.object(metric_grant_read, "_dao", return_value=dao),
        patch.object(evaluate_metrics, "_namespace_catalog", namespace_catalog),
        patch.object(evaluate_metrics, "_answering_source", answering_source),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_demo_files", return_value=(None, False)),
        patch.object(evaluate_metrics, "_with_shadow_warnings", lambda answer, *_: answer),
    ):
        response = evaluate_metrics.handler(event, None)
    return response["statusCode"], json.loads(response["body"]), executor.statements


@pytest.mark.parametrize("body", [REVENUE, MEMBERS], ids=["metric", "members"])
def test_an_unrestricted_caller_gets_the_answer(body: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    answer, statements = _call(body, _grant(), monkeypatch)
    assert answer["status"] == "ok", answer
    assert len(statements) == 1


@pytest.mark.parametrize("body", [REVENUE, MEMBERS], ids=["metric", "members"])
@pytest.mark.parametrize(
    "restriction",
    [{"tableAllowlist": ["customers"]}, {"tableAllowlist": []}, {"columnDenylist": {"orders": ["amount"]}}],
    ids=["table-not-allowed", "no-table-allowed", "column-denied"],
)
def test_a_restricted_caller_is_refused_before_any_execution(
    body: dict[str, Any], restriction: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    if body is MEMBERS and restriction != {"tableAllowlist": []}:
        pytest.skip("a members read of customers reads neither orders nor orders.amount")
    answer, statements = _call(body, _grant(**restriction), monkeypatch)
    assert (answer["status"], answer["answerExecutions"]) == ("refused", 0), answer
    assert statements == []


def test_the_members_read_is_refused_when_its_own_table_is_not_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    answer, statements = _call(MEMBERS, _grant(tableAllowlist=["orders"]), monkeypatch)
    assert (answer["status"], answer["answerExecutions"]) == ("refused", 0), answer
    assert statements == []


def test_evaluate_publishes_the_caller_column_scan_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A columnDenylist caller's scan columns are loaded and published before the SQL runs.

    Without the request scope, the firewall's stored-name rule would fall back to a
    per-call load and the executors' live-column re-check would not see the restricted
    tables. This proves the EvaluateMetrics Lambda publishes the scope like serve does.
    """
    from coa_serve.tier2 import table_columns

    class _RecordingCatalog:
        def __init__(self) -> None:
            self.requested: list[frozenset[str]] = []
            self.budgets: list[float | None] = []

        async def load(
            self, namespace: str, tables: frozenset[str], timeout_s: float | None = None
        ) -> dict[str, frozenset[str]]:
            self.requested.append(frozenset(tables))
            self.budgets.append(timeout_s)
            return {f"public.{t}": frozenset({"region", "channel", "customer_id"}) for t in tables}

    catalog = _RecordingCatalog()
    monkeypatch.setattr(table_columns, "_catalog", catalog)
    # A denylist on a column the metric does not read, so execution still happens.
    answer, statements = _call(REVENUE, _grant(columnDenylist={"customers": ["ssn"]}), monkeypatch)
    assert answer["status"] == "ok", answer
    assert len(statements) == 1
    assert catalog.requested == [frozenset({"customers"})]
    # The load runs inside a slice of the Lambda's deadline, never unbounded: a cold
    # DataZone load must not be able to push the request past it.
    assert catalog.budgets and all(b is not None and 0 < b <= 5.0 for b in catalog.budgets), catalog.budgets


class _FailingGrants:
    def query_all(self, params: Any) -> list[dict[str, Any]]:
        raise RuntimeError("ThrottlingException")


LATER = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("mode", ["strict", "report"])
@pytest.mark.parametrize(
    "dao",
    [
        _FailingGrants(),
        _Grants(_grant(allowedMetrics="revenue")),
        _Grants(_grant(tableAllowlist="customers")),
        _Grants(_grant(columnDenylist=["orders.amount"])),
    ],
    ids=["read-failed", "allowed-metrics-not-a-list", "table-allowlist-not-a-list", "column-denylist-not-a-map"],
)
def test_a_grant_that_cannot_be_read_is_a_retryable_503_in_either_mode(
    mode: str, dao: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed or malformed grant read is 503 "retry later" and runs no SQL; report mode relaxes only a read grant."""
    if mode == "report":
        monkeypatch.setenv("METRIC_GRANT_MODE", "report")
        monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", LATER)
    status, answer, statements = _respond(REVENUE, dao, monkeypatch)
    assert status == 503, answer
    assert statements == []


def test_report_mode_still_answers_a_metric_a_read_grant_does_not_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", LATER)
    answer, statements = _call(REVENUE, _grant(allowedMetrics=["other"]), monkeypatch)
    assert answer["status"] == "ok", answer
    assert len(statements) == 1
