# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every compiled SQL Tier 1 statement passes the existing SQL firewall before it executes.

The guard is the real ``SQLFirewall.validate`` in the statement's own dialect (as the EvaluateMetrics
handler wires it). Each count and measure read shape, ungrouped, grouped and time-grouped, on
PostgreSQL and on Trino, reaches the firewall first, and the engine receives the exact statement the
firewall admitted. A firewall denial is terminal with 0 executions.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_serve.tier1.metric_evaluate import evaluate_metrics
from coa_serve.tier1.metric_types import MeasureCatalog, RefusalReason
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError

from .test_metric_read_sql import CATALOG, JAZZ
from .test_metric_read_time import TIME_CATALOG

pytestmark = pytest.mark.unit

_FIREWALL_DIALECTS = {"POSTGRESQL": "postgres", "TRINO": "trino"}
_JAZZ = [{"segment": "interested_in", "params": {"topic": JAZZ}}]
_BUYERS = [{"segment": "buyers"}]


def _trino(catalog: MeasureCatalog) -> MeasureCatalog:
    datasets = {name: dataclasses.replace(d, dialect="TRINO") for name, d in catalog.datasets.items()}
    return dataclasses.replace(catalog, datasets=datasets)


class _Ordered:
    """Records the firewall check and the execution in the order they happen."""

    def __init__(self, dialect: str, firewall: SQLFirewall | None = None) -> None:
        self.events: list[tuple[str, str]] = []
        self._dialect = _FIREWALL_DIALECTS[dialect]
        self._firewall = firewall or SQLFirewall(cedar_authorizer=NullCedarAuthorizer())

    def guard(self, sql: str) -> str | None:
        self.events.append(("firewall", sql))
        try:
            self._firewall.validate(sql, dialect=self._dialect)
        except UnsafeSQLError as err:
            return str(err)
        return None

    async def execute(self, sql: str) -> list[dict[str, object]]:
        self.events.append(("execute", sql))
        return []


_COUNT = {"entity": "customer", "segments": _JAZZ, "read": "count"}
_UNGROUPED = [
    {"entity": "customer", "segments": _JAZZ, "metrics": [m]}
    for m in ("sum_amount", "avg_amount", "min_amount", "max_amount", "order_count", "product_count", "revenue")
]
_GROUPED = [
    {"entity": "customer", "segments": _JAZZ, "metrics": [m], "groupBy": [{"field": "customers.region"}]}
    for m in ("sum_amount", "avg_amount", "order_count")
]
_TIME_GROUPED = {
    "entity": "customer",
    "segments": _BUYERS,
    "metrics": ["sum_amount"],
    "groupBy": [{"field": "orders.order_ts", "grain": "MONTH"}],
    "timeRange": {"period": "last_quarter", "reference": "2026-10-19T12:00:00+01:00"},
}
_CASES = [(CATALOG, r) for r in (_COUNT, *_UNGROUPED, *_GROUPED)] + [(TIME_CATALOG, _TIME_GROUPED)]


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
@pytest.mark.parametrize(("catalog", "request_"), _CASES)
async def test_measure_sql_passes_firewall_before_execution(dialect, catalog, request_) -> None:
    catalog = _trino(catalog) if dialect == "TRINO" else catalog
    seam = _Ordered(dialect)
    result = await evaluate_metrics(request_, catalog, seam.execute, guard=seam.guard)
    assert result.sql is not None, result.refusal
    assert seam.events == [("firewall", result.sql), ("execute", result.sql)]
    assert result.answer_executions == 1


class _DenyingFirewall(SQLFirewall):
    @staticmethod
    def check_statement_type(sql: str) -> None:
        raise UnsafeSQLError("denied by the firewall")


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
@pytest.mark.parametrize("request_", [_COUNT, _UNGROUPED[0], _GROUPED[0]])
async def test_a_firewall_denial_is_terminal_with_zero_executions(dialect, request_) -> None:
    catalog = _trino(CATALOG) if dialect == "TRINO" else CATALOG
    seam = _Ordered(dialect, _DenyingFirewall(cedar_authorizer=NullCedarAuthorizer()))
    result = await evaluate_metrics(request_, catalog, seam.execute, guard=seam.guard)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.GUARD_DENIED
    assert result.refusal.detail == "denied by the firewall"
    assert result.answer_executions == 0
    assert [kind for kind, _ in seam.events] == ["firewall"]
