# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Behavioral tests: composed SQL is EXECUTED (SQLite) on a member table that is not one
row per member — the Olist shape, where a person gets a new ``customers`` row per order.

These assert answers, not SQL shape: a condition means "the member has SOME fact matching
it", evaluated per member (``member_key``), never per member-table row.
"""

from __future__ import annotations

import sqlite3

import pytest
import sqlglot
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.metric_types import (
    Agg,
    ComposeOk,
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
    Polarity,
    Read,
    Relationship,
    ResolvedCall,
)

pytestmark = pytest.mark.unit

# person -> customer rows (one per order) -> orders -> items(category)
#   P1: row c1 (sao paulo) ordered watches;  row c2 (rio) ordered telephony
#   P2: row c3 (sao paulo) ordered watches
#   P3: row c4 (rio)       ordered telephony and furniture (same order)
_ROWS = """
CREATE TABLE customers (customer_id TEXT, customer_unique_id TEXT, customer_city TEXT);
CREATE TABLE orders (order_id TEXT, customer_id TEXT);
CREATE TABLE items (order_id TEXT, category TEXT);
INSERT INTO customers VALUES ('c1','P1','sao paulo'),('c2','P1','rio'),('c3','P2','sao paulo'),('c4','P3','rio');
INSERT INTO orders VALUES ('o1','c1'),('o2','c2'),('o3','c3'),('o4','c4');
INSERT INTO items VALUES ('o1','watches'),('o2','telephony'),('o3','watches'),('o4','telephony'),('o4','furniture');
"""

_SPACE = MemberSpace(
    source_table="customers",
    member_key="c.customer_unique_id",
    dimensions={"city": "c.customer_city"},
)
_BOUGHT = FragmentMetric(
    name="bought_category",
    joins=(
        Join("orders", "o", (JoinOn("o.customer_id", "c.customer_id"),), Relationship.ONE_TO_MANY),
        Join("items", "i", (JoinOn("i.order_id", "o.order_id"),), Relationship.ONE_TO_MANY),
    ),
    filters=(Filter("i.category", Op.EQ, param="category"),),
    parameters={"category": MetricParameter("category", ParamType.ENTITY, entity_class="category")},
)


def _city(v: str) -> FragmentMetric:
    return FragmentMetric(name="attr:city", filters=(Filter("c.customer_city", Op.EQ, value=v),))


def _run(*conditions: Condition, read: Read = Read.COUNT) -> list[tuple]:
    r = compose(ResolvedCall(space=_SPACE, conditions=conditions, read=read))
    assert isinstance(r, ComposeOk), r
    db = sqlite3.connect(":memory:")
    db.executescript(_ROWS)
    sql = sqlglot.transpile(r.sql, read="trino", write="sqlite")[0]
    return sorted(db.execute(sql).fetchall())


def _bought(cat: str, polarity: Polarity = Polarity.INCLUDE) -> Condition:
    return Condition(_BOUGHT, params={"category": cat}, polarity=polarity)


def test_two_conditions_satisfied_in_different_rows_count_the_member() -> None:
    # P1 bought watches and telephony in DIFFERENT orders (different customer rows).
    assert _run(_bought("watches"), _bought("telephony")) == [(1,)]


def test_members_read_returns_people_not_rows() -> None:
    assert _run(_bought("watches"), read=Read.MEMBERS) == [("P1",), ("P2",)]


def test_exclusion_applies_across_all_of_the_members_rows() -> None:
    # "watches but not telephony": P1 bought telephony in another order → excluded; only P2.
    assert _run(_bought("watches"), _bought("telephony", Polarity.EXCLUDE), read=Read.MEMBERS) == [("P2",)]


def test_member_attribute_is_person_level() -> None:
    # "in rio and bought watches": P1 has a rio row and a watches order (other row) → counted.
    assert _run(Condition(_city("rio")), _bought("watches"), read=Read.MEMBERS) == [("P1",)]


def test_attribute_exclusion_is_null_safe_and_person_level() -> None:
    # "not in sao paulo": P1 has a sao paulo row → excluded; P3 only rio → kept.
    assert _run(Condition(_city("sao paulo"), polarity=Polarity.EXCLUDE), read=Read.MEMBERS) == [("P3",)]


def test_unique_member_rows_give_the_same_answers() -> None:
    # Where the member table IS one row per member (key = join anchor), the existence form
    # correlates directly on the key — same answers as the plain join.
    space = MemberSpace(source_table="customers", member_key="c.customer_id")
    r = compose(ResolvedCall(space=space, conditions=(_bought("watches"), _bought("telephony")), read=Read.COUNT))
    assert isinstance(r, ComposeOk)
    assert "customers c_k" not in r.sql  # no self-join when anchored on the member key
    db = sqlite3.connect(":memory:")
    db.executescript(_ROWS)
    # per customer row, nobody bought both in one row → 0 (row-level members, by definition)
    assert db.execute(sqlglot.transpile(r.sql, read="trino", write="sqlite")[0]).fetchall() == [(0,)]


def test_exclusion_with_a_measure_is_also_person_level() -> None:
    # "buyers count, watches but not telephony" with a measure: the measure path used its own
    # row-level NOT EXISTS, so P1 (telephony on ANOTHER customer row) was kept → 2. An
    # exclusion means the same thing on every path: the person has no telephony → only P2.
    counted = FragmentMetric(
        name=_BOUGHT.name,
        joins=_BOUGHT.joins,
        filters=_BOUGHT.filters,
        parameters=_BOUGHT.parameters,
        measures={"buyers": MetricMeasure("buyers", Agg.COUNT)},
    )
    include = Condition(counted, params={"category": "watches"})
    r = compose(
        ResolvedCall(
            space=_SPACE,
            conditions=(include, _bought("telephony", Polarity.EXCLUDE)),
            read=Read.COUNT,
            measure="buyers",
        )
    )
    assert isinstance(r, ComposeOk), r
    db = sqlite3.connect(":memory:")
    db.executescript(_ROWS)
    assert db.execute(sqlglot.transpile(r.sql, read="trino", write="sqlite")[0]).fetchall() == [(1,)]
