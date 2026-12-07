# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Segments under a measure are semi-joins on the member key, never inline joins.

Data is the MEASURES section 2 example: C1 has two jazz interest rows, so an inline
segment join repeats each of C1's orders and SUM(amount) for jazz fans becomes 330.00
instead of 180.00.
"""

from __future__ import annotations

import sqlite3

import pytest
import sqlglot
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.metric_types import (
    Agg,
    ComposeOk,
    ComposeRefusal,
    Condition,
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricMeasure,
    MetricParameter,
    Op,
    ParamType,
    Read,
    RefusalReason,
    ResolvedCall,
)
from sqlglot import exp

pytestmark = pytest.mark.unit

_SPACE = MemberSpace(source_table="customers", member_key="c.customer_id", dimensions={"region": "c.region"})

_ROWS = """
CREATE TABLE customers (customer_id TEXT, region TEXT, credit INTEGER);
INSERT INTO customers VALUES ('C1', 'West', 1000), ('C2', 'East', 500), ('C3', 'West', 200);
CREATE TABLE interests (customer_id TEXT, topic TEXT);
INSERT INTO interests VALUES ('C1', 'jazz'), ('C1', 'jazz'), ('C2', 'jazz'), ('C1', 'soccer');
CREATE TABLE orders (order_id TEXT, customer_id TEXT, product TEXT, amount INTEGER);
INSERT INTO orders VALUES ('O1', 'C1', 'P1', 100), ('O2', 'C1', 'P2', 50), ('O3', 'C2', 'P1', 30),
  ('O4', 'C3', 'P3', 20), ('O5', 'C2', 'P2', NULL);
"""

_ORDERS = Join("orders", "o", (JoinOn("o.customer_id", "c.customer_id"),))
_MEASURES = {
    "spend": MetricMeasure("spend", Agg.SUM, joins=(_ORDERS,), column="o.amount"),
    "avg_spend": MetricMeasure("avg_spend", Agg.AVG, joins=(_ORDERS,), column="o.amount"),
    "min_spend": MetricMeasure("min_spend", Agg.MIN, joins=(_ORDERS,), column="o.amount"),
    "max_spend": MetricMeasure("max_spend", Agg.MAX, joins=(_ORDERS,), column="o.amount"),
}


def _interested(measures: dict[str, MetricMeasure] | None = None) -> FragmentMetric:
    return FragmentMetric(
        name="interested_in",
        joins=(Join("interests", "i", (JoinOn("i.customer_id", "c.customer_id"),)),),
        filters=(Filter("i.topic", Op.EQ, param="topic"),),
        parameters={"topic": MetricParameter("topic", ParamType.ENTITY)},
        measures=dict(_MEASURES) if measures is None else measures,
    )


def _jazz(measure: str, **kw) -> ResolvedCall:
    return ResolvedCall(space=_SPACE, conditions=(Condition(_interested(), {"topic": "jazz"}),), measure=measure, **kw)


def _run(sql: str) -> list[tuple]:
    db = sqlite3.connect(":memory:")
    db.executescript(_ROWS)
    return db.execute(sqlglot.transpile(sql, read="trino", write="sqlite")[0]).fetchall()


def _sql(call: ResolvedCall) -> str:
    composed = compose(call)
    assert isinstance(composed, ComposeOk), composed
    return composed.sql


def test_jazz_sum_counts_each_order_once_despite_duplicate_witnesses() -> None:
    assert _run(_sql(_jazz("spend"))) == [(180,)]


def test_jazz_avg_is_per_order_not_per_witness() -> None:
    assert _run(_sql(_jazz("avg_spend"))) == [(60.0,)]


@pytest.mark.parametrize(("measure", "expected"), [("min_spend", 30), ("max_spend", 100)])
def test_jazz_min_max_are_unchanged_by_duplicate_witnesses(measure: str, expected: int) -> None:
    assert _run(_sql(_jazz(measure))) == [(expected,)]


def test_grouped_jazz_sum_by_region() -> None:
    assert sorted(_run(_sql(_jazz("spend", group_by="region")))) == [("East", 30), ("West", 150)]


def test_each_segment_is_one_exists_correlated_on_the_member_key() -> None:
    tree = sqlglot.parse_one(_sql(_jazz("spend")), read="trino")
    outer_tables = {t.name for t in tree.find_all(exp.Table) if t.find_ancestor(exp.Exists) is None}
    assert outer_tables == {"customers", "orders"}
    exists = list(tree.find_all(exp.Exists))
    assert len(exists) == 1
    correlations = {eq.sql() for eq in exists[0].find_all(exp.EQ) if "c.customer_id" in eq.sql()}
    assert correlations == {"i_0.customer_id = c.customer_id"}


def test_measure_over_a_segment_alias_is_refused() -> None:
    # The segment's rows are only an existence test, so a measure column on the segment's
    # own alias (i.topic here) has no rows to aggregate; refuse rather than join it inline.
    leaky = _interested({"topics": MetricMeasure("topics", Agg.MAX, column="i.topic")})
    r = compose(ResolvedCall(space=_SPACE, conditions=(Condition(leaky, {"topic": "jazz"}),), measure="topics"))
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.FAN_OUT_RISK


def test_members_and_count_reads_are_unchanged() -> None:
    call = ResolvedCall(space=_SPACE, conditions=(Condition(_interested(), {"topic": "jazz"}),), read=Read.COUNT)
    assert _sql(call) == (
        "SELECT COUNT(DISTINCT c.customer_id) AS n\n"
        "FROM customers c\n"
        "WHERE EXISTS (SELECT 1 FROM interests i_0 WHERE i_0.customer_id = c.customer_id AND i_0.topic = 'jazz')"
    )
    assert _run(_sql(call)) == [(2,)]
