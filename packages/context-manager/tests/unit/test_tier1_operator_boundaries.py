# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Declared-operator boundaries, executed: every declared operator at the threshold, at 0,
one step either side of it, and for members with no row, two rows or a NULL score.

The compiled count and the members it counts run on an in-memory SQLite copy of the hand data, and the
answer is checked against a hand oracle. C1 scores exactly 0.5, C2 scores 0, C3 scores 0.9, and C4 has
no interest row, so absence ``no_row_or_edge`` never selects it. In the epsilon table E1 scores
0.5000000001, E2 0.4999999999, E3 has two rows (0.2 and 0.5), E4 one NULL score and E5 no row.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

import pytest
from coa_serve.tier1.governed_catalog import measure_catalog
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import BoundSegment, MetricRead

from .test_tier1_declared_operator import _catalog

pytestmark = pytest.mark.unit

_SCORES = {"C1": "0.5", "C2": "0", "C3": "0.9"}
_CUSTOMERS = ("C1", "C2", "C3", "C4")
_ORACLE = {
    (">", "0.5"): ["C3"],
    (">=", "0.5"): ["C1", "C3"],
    ("<", "0.5"): ["C2"],
    ("<=", "0.5"): ["C1", "C2"],
    ("=", "0.5"): ["C1"],
    (">", "0"): ["C1", "C3"],
    (">=", "0"): ["C1", "C2", "C3"],
    ("<", "0"): [],
    ("<=", "0"): ["C2"],
    ("=", "0"): ["C2"],
}
_EPSILON_ROWS = [("E1", "0.5000000001"), ("E2", "0.4999999999"), ("E3", "0.2"), ("E3", "0.5"), ("E4", None)]
_EPSILON_CUSTOMERS = ("E1", "E2", "E3", "E4", "E5")
_EPSILON_ORACLE = {
    (">", "0.5"): ["E1"],
    (">=", "0.5"): ["E1", "E3"],
    ("<", "0.5"): ["E2", "E3"],
    ("<=", "0.5"): ["E2", "E3"],
    ("=", "0.5"): ["E3"],
    (">", "0.5000000001"): [],
    (">=", "0.5000000001"): ["E1"],
    ("<", "0.5000000001"): ["E2", "E3"],
    ("<=", "0.5000000001"): ["E1", "E2", "E3"],
    ("=", "0.5000000001"): ["E1"],
    (">", "0.4999999999"): ["E1", "E3"],
    (">=", "0.4999999999"): ["E1", "E2", "E3"],
    ("<", "0.4999999999"): ["E3"],
    ("<=", "0.4999999999"): ["E2", "E3"],
    ("=", "0.4999999999"): ["E2"],
}
_COUNT = "SELECT COUNT(DISTINCT f.customer_id) AS member_count"


def _shop(customers: tuple[str, ...], rows: list[tuple[str, str | None]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH ':memory:' AS shop")
    conn.execute("CREATE TABLE shop.customers (customer_id TEXT PRIMARY KEY, region TEXT)")
    conn.execute("CREATE TABLE shop.interests (interest_id TEXT PRIMARY KEY, customer_id TEXT, score NUMERIC)")
    conn.executemany("INSERT INTO shop.customers VALUES (?, 'us')", [(c,) for c in customers])
    numbered = [(f"I{i}", c, score) for i, (c, score) in enumerate(rows)]
    conn.executemany("INSERT INTO shop.interests VALUES (?, ?, CAST(? AS NUMERIC))", numbered)
    return conn


@pytest.fixture(scope="module")
def db() -> Iterator[sqlite3.Connection]:
    conn = _shop(_CUSTOMERS, list(_SCORES.items()))
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def epsilon_db() -> Iterator[sqlite3.Connection]:
    conn = _shop(_EPSILON_CUSTOMERS, _EPSILON_ROWS)
    yield conn
    conn.close()


def _compiled(declared: str, threshold: str) -> str:
    projected = measure_catalog(_catalog(declared), "N1")
    read = MetricRead("customer", "member_count", (BoundSegment("scored", {"threshold": threshold}),))
    compiled = compile_read(read, projected)
    assert isinstance(compiled, CompiledRead), compiled
    assert measure_shape_error(compiled.sql, projected, dialect="POSTGRESQL") is None
    return compiled.sql


def _check(conn: sqlite3.Connection, declared: str, threshold: str, expected: list[str]) -> None:
    sql = _compiled(declared, threshold)
    assert f"s0.score {declared} {threshold}" in sql
    members_sql = sql.replace(_COUNT, "SELECT DISTINCT f.customer_id")
    assert members_sql != sql
    assert sorted(r[0] for r in conn.execute(members_sql)) == expected
    assert conn.execute(sql).fetchone()[0] == len(expected)


@pytest.mark.parametrize(("declared", "threshold"), _ORACLE.keys(), ids=[f"{o}{t}" for o, t in _ORACLE])
def test_each_operator_selects_the_hand_members(db: sqlite3.Connection, declared: str, threshold: str) -> None:
    _check(db, declared, threshold, _ORACLE[(declared, threshold)])


@pytest.mark.parametrize(("declared", "threshold"), _EPSILON_ORACLE.keys(), ids=[f"{o}{t}" for o, t in _EPSILON_ORACLE])
def test_each_operator_one_step_either_side_of_the_threshold(
    epsilon_db: sqlite3.Connection, declared: str, threshold: str
) -> None:
    _check(epsilon_db, declared, threshold, _EPSILON_ORACLE[(declared, threshold)])
