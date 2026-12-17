# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A small fixture database, run through the real Tier-1 matcher and composer.

Tests built on it assert the COUNT a question is answered with, or that Tier 1 declines it, never a
substring of the composed SQL. ``CUSTOMERS`` is the whole database; every expected count below is
read off it.
"""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import AsyncMock

from coa_serve.clients.base import QueryResult
from coa_serve.models import InvokeRequest
from coa_serve.tier1 import fragment_serve
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
)
from coa_serve.tier1.value_index import StaticValueProvider
from coa_serve.tier1.values import MappingValueResolver

from tests.unit.test_orchestrator_routing import _build

# (customer_id, city, total_amount)
CUSTOMERS: tuple[tuple[int, str, float], ...] = (
    (1, "seattle", 150),
    (2, "denver", 150),
    (3, "denver", 99),
    (4, "denver", 50),
    (5, "seattle", 5),
    (6, "denver", 0.99),
    (7, "seattle", 0.4),
)

BIG_SPENDERS = 2  # total > 100: customers 1, 2
BIG_SPENDERS_IN_SEATTLE = 1
BIG_SPENDERS_IN_DENVER = 1
ALL_IN_DENVER = 4

_SPACE = MemberSpace(
    source_table="customers",
    member_key="c.customer_id",
    dimensions={"city": "c.city"},
    subject=("customer", "customers"),
)

RESOLVER = MappingValueResolver({"denver": "city", "seattle": "city"})


def definitions() -> list[MetricDefinition]:
    """The one governed metric: big_spenders, one NUMBER cutoff defaulting to 100."""
    frag = FragmentMetric(
        name="big_spenders",
        joins=(
            Join(
                "customer_order_totals",
                "t",
                (JoinOn("t.customer_id", "c.customer_id"),),
                Relationship.ONE_TO_ONE,
            ),
        ),
        filters=(Filter("t.total_amount", Op.GT, param="min_total"),),
        parameters={"min_total": MetricParameter("min_total", ParamType.NUMBER, default=100)},
        presets={"vip": {"min_total": 500}},
    )
    return [
        MetricDefinition(
            metric_id="m1",
            name="big_spenders",
            namespace="ns",
            data_source_id="ds",
            source_table="customers",
            synonyms=["spent", "big spenders"],
            fragment=frag,
            member_space=_SPACE,
        )
    ]


def connect() -> sqlite3.Connection:
    """A fresh in-memory database holding ``CUSTOMERS``."""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, city TEXT)")
    db.execute("CREATE TABLE customer_order_totals (customer_id INTEGER, total_amount NUMERIC)")
    for cid, city, total in CUSTOMERS:
        db.execute("INSERT INTO customers VALUES (?, ?)", (cid, city))
        db.execute("INSERT INTO customer_order_totals VALUES (?, ?)", (cid, total))
    return db


def run_sql(sql: str) -> list[tuple]:
    """Execute composed SQL on the fixture database."""
    db = connect()
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def answer(sql: str) -> int:
    """What the user is told: the single count, or the number of members a listing returns."""
    rows = run_sql(sql)
    if len(rows) == 1 and len(rows[0]) == 1 and "COUNT(" in sql.upper():
        return int(rows[0][0])
    return len(rows)


async def count_or_decline(question: str) -> int | None:
    """The count the real fragment matcher and composer answer ``question`` with; None when Tier 1 declines."""
    result = await fragment_serve.resolve_or_decline(question, definitions(), RESOLVER)
    sql = getattr(result, "sql", None)
    return None if sql is None else answer(sql)


# ── Through the routed orchestrator ─────────────────────────────────────────


class _Metrics:
    """The metric catalog edge: only the governed fragment definitions, so Tier 1 runs the real matcher."""

    loaded = False

    async def match(self, _query, _namespace, _permitted=None, *, compose_fragments=False):  # noqa: ARG002
        return MetricMatch(found=False)

    async def ensure_namespace_loaded(self, _namespace) -> None:
        return None

    def fragment_definitions(self, _namespace) -> list[MetricDefinition]:
        return definitions()

    def exact_name_synonym_match(self, *_args, **_kwargs):
        return MetricMatch(found=False)

    def fuzzy_match(self, *_args, **_kwargs):
        return MetricMatch(found=False)

    def is_fragment(self, _metric_id) -> bool:
        return False

    def list_all(self, _namespace) -> list[dict]:
        return []

    async def list_loaded(self, _namespace) -> list[dict]:
        return []

    def is_stale(self, _namespace) -> bool:
        return False


class Chat:
    """A routed orchestrator whose Tier 1 is the real matcher and composer over the fixture database.

    The classifier is a stub that reads the earlier turn, as it would: it answers every question with the
    stand-alone rewrite ``rewrite`` (which is what a follow-up needs and a complete question does not).
    """

    def __init__(self, rewrite: str, history: list[str]) -> None:
        verdict = json.dumps({"tiers": ["metric"], "operation": "lookup", "resolved_query": rewrite})
        self.metrics = _Metrics()
        self.env = _build(verdict=verdict, metric_resolver=self.metrics, executor_rows=[])  # type: ignore[arg-type]
        self.executed: list[str] = []

        async def execute(sql, *_args, **_kwargs):
            self.executed.append(sql)
            rows = run_sql(sql)
            names = ["n"] if len(rows) == 1 and len(rows[0]) == 1 else ["customer_id"]
            return QueryResult(
                rows=[dict(zip(names, r, strict=False)) for r in rows],
                columns=names,
                row_count=len(rows),
                truncated=False,
            )

        self.env.orch._query_executor.execute = AsyncMock(side_effect=execute)
        self.env.orch._value_provider = StaticValueProvider(RESOLVER)
        self._history = [{"role": "user", "content": q} for q in history]
        self._request = InvokeRequest

    async def ask(self, question: str):
        """The response to ``question`` asked after the chat's earlier turns."""
        return await self.env.orch.resolve(
            self._request(query=question, namespace="ns1"), conversation_history=self._history
        )

    async def count(self, question: str) -> int | None:
        """The count Tier 1 answered ``question`` with; None when Tier 1 did not answer it."""
        before = len(self.executed)
        response = await self.ask(question)
        if response.result.tier != 1 or len(self.executed) == before:
            return None
        return answer(self.executed[-1])
