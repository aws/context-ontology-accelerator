# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A count-threshold segment: members whose distinct related facts along a path satisfy a stated bound.

``placed_orders`` counts a member's orders that have a product. Fixture counts: C1 2, C2 2, C3 1, C8 0, C9 3. A bound
admitting 0 includes C8, who placed nothing. Every read shape is checked against SQLite over the same rows, and the
guards refuse a query whose count helper or threshold differs from the registered one.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest
from measure_support import AMOUNT, CUSTOMER, ID, PLACED, PRODUCT, REGION, WEIGHT, XSD, interest, write_fixture

from coa_metric_graph.grammar import parse_body
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

PLACED_ORDERS = {
    "queryBackend": "SPARQL",
    "dataSourceId": "fm",
    "memberKey": "?member",
    "name": "placed_orders",
    "body": f"SELECT ?member WHERE {{ ?member <{PLACED}> ?order . ?order <{PRODUCT}> ?product . }} "
    "GROUP BY ?member HAVING (COUNT(DISTINCT ?order) >= ?orders)",
    "parameters": {
        "orders": {"type": "number", "default": 1, "minimum": 0, "maximum": 50,
                   "binding": {"kind": "literal", "datatype": XSD + "decimal"}},
    },
}  # fmt: skip
ROWS = """
CREATE TABLE customers (id TEXT, region TEXT);
CREATE TABLE orders (id TEXT, customer TEXT, product TEXT, amount_cents INTEGER);
INSERT INTO customers VALUES ('C1', 'West'), ('C2', 'East'), ('C3', 'West'), ('C8', 'North'), ('C9', 'East');
INSERT INTO orders VALUES ('O1', 'C1', 'P1', 10000), ('O2', 'C1', 'P2', 5000), ('O3', 'C2', 'P1', 3000),
  ('O4', 'C3', 'P3', 2000), ('O5', 'C2', 'P2', NULL), ('Q1', 'C9', 'P1', NULL), ('Q2', 'C9', 'P2', NULL),
  ('Q3', 'C9', 'P3', NULL);
CREATE TABLE jazz (customer TEXT);
INSERT INTO jazz VALUES ('C1'), ('C2');
CREATE VIEW counted AS SELECT c.id AS id, c.region AS region, COUNT(DISTINCT o.id) AS n
  FROM customers c LEFT JOIN orders o ON o.customer = c.id AND o.product IS NOT NULL GROUP BY c.id;
"""
SQL_OPS = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "eq": "="}


@pytest.fixture(scope="module")
def oracle() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(ROWS)
    return db


def placed(operator: str, value: object, **extra: object) -> dict[str, object]:
    return {"segment": "placed_orders", "params": {"orders": {"operator": operator, "value": value}}, **extra}


def where(operator: str, value: object) -> str:
    if operator == "between":
        assert isinstance(value, list)
        low, high = value
        return f"(n >= {low} AND n <= {high})"
    return f"n {SQL_OPS[operator]} {value}"


def paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    return write_fixture(tmp_path, "COUNTS", extra_segments=(PLACED_ORDERS,))


def members(db: sqlite3.Connection, condition: str) -> int:
    return int(db.execute(f"SELECT COUNT(*) FROM counted WHERE {condition}").fetchone()[0])


BOUNDS = [("gt", 2), ("gte", 2), ("lt", 1), ("lt", 2), ("lte", 1), ("eq", 0), ("eq", 2), ("between", [0, 1]),
          ("between", [1, 2]), ("gte", 0)]  # fmt: skip


@pytest.mark.parametrize(("operator", "value"), BOUNDS)
def test_every_operator_counts_as_sql_does_zero_included(
    tmp_path: Path, oracle: sqlite3.Connection, operator: str, value: object
) -> None:
    answer = execute_measure(*paths(tmp_path), {"segments": [placed(operator, value)], "metrics": ["member_count"]})
    assert answer.get("value") == members(oracle, where(operator, value)), answer


def test_the_default_threshold_is_at_least_one(tmp_path: Path, oracle: sqlite3.Connection) -> None:
    request = {"segments": [{"segment": "placed_orders", "params": {}}], "metrics": ["member_count"]}
    assert execute_measure(*paths(tmp_path), request)["value"] == members(oracle, "n >= 1") == 4


JAZZ_SQL = "id IN (SELECT customer FROM jazz)"
COMBINED = {
    "not-beside-jazz": ([interest(), placed("gte", 3, polarity="exclude")], "AND", f"{JAZZ_SQL} AND NOT n >= 3"),
    "not-between-beside-jazz": (
        [interest(), placed("between", [2, 2], polarity="exclude")], "AND", f"{JAZZ_SQL} AND NOT (n >= 2 AND n <= 2)"
    ),
    "zero-or-jazz": ([placed("lt", 1), interest()], "OR", f"n < 1 OR {JAZZ_SQL}"),
    "two-counts": ([placed("gte", 1), placed("lte", 2)], "AND", "n >= 1 AND n <= 2"),
    "not-jazz-beside-few": (
        [placed("lte", 1), {**interest(), "polarity": "exclude"}], "AND", f"n <= 1 AND NOT {JAZZ_SQL}"
    ),
}  # fmt: skip


@pytest.mark.parametrize("anchor", [False, True])
@pytest.mark.parametrize("name", sorted(COMBINED))
def test_not_and_or_compose_with_a_count(tmp_path: Path, oracle: sqlite3.Connection, name: str, anchor: bool) -> None:
    segments, logic, condition = COMBINED[name]
    request = {"segments": segments, "segmentLogic": logic, "metrics": ["member_count"]}
    answer = execute_measure(*paths(tmp_path), request, anchor=anchor)
    assert answer.get("value") == members(oracle, condition), answer


SHARED = {
    "and": {"segments": [placed("gte", 1), placed("lte", 2)]},
    "excluded-beside-or": {
        "segments": [placed("gte", 3, polarity="exclude")],
        "segmentGroups": [{"logic": "OR", "segments": [interest(), placed("gte", 1)]}],
    },
}  # fmt: skip


@pytest.mark.parametrize("metric", ["member_count", "sum_amount"])
@pytest.mark.parametrize("name", sorted(SHARED))
def test_thresholds_on_one_count_share_its_helper(tmp_path: Path, name: str, metric: str) -> None:
    """Each side counts a segment's facts once, whatever bounds the request puts on that count."""
    one = compile_measure(*paths(tmp_path), {"segments": [placed("gte", 1)], "metrics": [metric]}).query
    item = compile_measure(*paths(tmp_path), {**SHARED[name], "metrics": [metric]})
    guard_measure_query(item.query, item.spec, item.source)
    assert item.query.count("OPTIONAL { SELECT") == one.count("OPTIONAL { SELECT"), item.query


@pytest.mark.parametrize(
    ("name", "condition"),
    [("and", "n >= 1 AND n <= 2"), ("excluded-beside-or", f"NOT n >= 3 AND ({JAZZ_SQL} OR n >= 1)")],
)
def test_a_shared_count_helper_answers_as_sql_does(
    tmp_path: Path, oracle: sqlite3.Connection, name: str, condition: str
) -> None:
    answer = execute_measure(*paths(tmp_path), {**SHARED[name], "metrics": ["member_count"]})
    assert answer.get("value") == members(oracle, condition), answer


def grouped(db: sqlite3.Connection, select: str, condition: str) -> list[tuple[object, object]]:
    return [tuple(row) for row in db.execute(f"{select} WHERE {condition} GROUP BY region ORDER BY region")]


def test_a_grouped_member_count_and_a_fact_measure_read_the_count(tmp_path: Path, oracle: sqlite3.Connection) -> None:
    fixture = paths(tmp_path)
    by_region = {"segments": [placed("lte", 1)], "metrics": ["member_count"], "groupBy": [{"field": "region"}]}
    groups = execute_measure(*fixture, by_region)["groups"]
    assert [(g["key"], g["value"]) for g in groups] == grouped(oracle, "SELECT region, COUNT(*) FROM counted", "n <= 1")
    total = execute_measure(*fixture, {"segments": [placed("gte", 2)], "metrics": ["sum_amount"]})["value"]
    cents = oracle.execute(
        "SELECT SUM(amount_cents) FROM orders WHERE customer IN (SELECT id FROM counted WHERE n >= 2)"
    ).fetchone()[0]
    assert Decimal(str(total)) == Decimal(cents) / 100
    facts = execute_measure(*fixture, {**by_region, "segments": [placed("gte", 2)], "metrics": ["order_count"]})
    expected = [tuple(row) for row in oracle.execute(
        "SELECT c.region, COUNT(o.id) FROM counted c JOIN orders o ON o.customer = c.id WHERE c.n >= 2 "
        "GROUP BY c.region ORDER BY c.region")]  # fmt: skip
    assert [(g["key"], g["value"]) for g in facts["groups"]] == expected


def test_a_members_read_lists_the_members_with_none(tmp_path: Path, oracle: sqlite3.Connection) -> None:
    request = {"segments": [placed("lt", 2)], "read": "members", "maxMembers": 10}
    answer = execute_measure(*paths(tmp_path), request)
    expected = [ID + row[0] for row in oracle.execute("SELECT id FROM counted WHERE n < 2 ORDER BY id")]
    assert [m["value"] for m in answer["members"]] == expected


def test_without_a_member_class_a_count_is_refused(tmp_path: Path) -> None:
    fixture = write_fixture(tmp_path, "COUNTS", extra_segments=(PLACED_ORDERS,), member_class=None)
    for read in ("count", "members"):
        answer = execute_measure(*fixture, {"segments": [placed("lt", 2)], "read": read, "maxMembers": 10})
        assert answer["status"] == "refused" and answer["code"] in ("unsupported_feature", "missing_declaration")


Tamper = Callable[[str], str]
TAMPERS: dict[str, Tamper] = {
    "path-predicate": lambda q: q.replace(f"<{PRODUCT}>", f"<{WEIGHT}>"),
    "operator": lambda q: re.sub(r"(COALESCE\(\?c0_n, 0\)) >= ", r"\1 > ", q),
    "counted-variable": lambda q: re.sub(r"COUNT\(DISTINCT \?c0_v1\)", "COUNT(DISTINCT ?c0_v2)", q),
    "not-distinct": lambda q: q.replace("COUNT(DISTINCT ?c0_v1)", "COUNT(?c0_v1)"),
    "extra-pattern": lambda q: q.replace("WHERE { ?member <", f'WHERE {{ ?member <{REGION}> "West" . ?member <', 1),
    "unbound-hop": lambda q: q.replace(f"WHERE {{ ?member <{PLACED}>", f"WHERE {{ ?c0_x <{PLACED}>"),
    "zero-dropped": lambda q: q.replace("COALESCE(?c0_n, 0)", "?c0_n"),
    "threshold": lambda q: q.replace('COALESCE(?c0_n, 0) >= "2.0"', 'COALESCE(?c0_n, 0) >= "1.0"'),
    "class-in-helper": lambda q: q.replace("WHERE { ?member <", f"WHERE {{ ?member a <{CUSTOMER}> . ?member <", 1),
    "helper-filtered": lambda q: q.replace(" } GROUP BY ?member", f" FILTER (?c0_v1 != <{ID}O1>) }} GROUP BY ?member"),
    "helper-dropped": lambda q: re.sub(r"OPTIONAL \{ SELECT .*? GROUP BY \?member \}", "", q),
}  # fmt: skip
READS = {
    "count": {"segments": [placed("gte", 2)], "metrics": ["member_count"]},
    "grouped-sum": {"segments": [placed("gte", 2)], "metrics": ["sum_amount"], "groupBy": [{"field": "region"}]},
    "grouped-members": {"segments": [placed("gte", 2)], "metrics": ["member_count"], "groupBy": [{"field": "region"}]},
}


@pytest.mark.parametrize("read", sorted(READS))
@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_the_guard_refuses_a_tampered_count(tmp_path: Path, read: str, name: str) -> None:
    item = compile_measure(*paths(tmp_path), READS[read])
    guard_measure_query(item.query, item.spec, item.source)
    query = TAMPERS[name](item.query)
    assert query != item.query, item.query
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    assert caught.value.payload.stage == "guard", caught.value.payload


@pytest.mark.parametrize("outer", ["?v", "?f", "?d"])
def test_the_guard_refuses_a_helper_joined_on_an_outer_variable(tmp_path: Path, outer: str) -> None:
    item = compile_measure(*paths(tmp_path), READS["grouped-sum"])
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(item.query.replace("?c0_n", outer), item.spec, item.source)
    assert caught.value.payload.stage == "guard", caught.value.payload


def test_a_threshold_that_is_also_a_pattern_value_is_refused() -> None:
    text = f"SELECT ?member WHERE {{ ?member <{PLACED}> ?order . ?order <{WEIGHT}> ?orders . }} " + (
        "GROUP BY ?member HAVING (COUNT(DISTINCT ?order) >= ?orders)"
    )
    with pytest.raises(AdmissionError) as caught:
        parse_body(text, "member", {"orders"})
    assert caught.value.payload.code == "unbound_variable", caught.value.payload


COUNT_PATTERN = f"SELECT ?member WHERE {{ ?member <{PLACED}> ?order . }} "


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (COUNT_PATTERN + "GROUP BY ?order HAVING (COUNT(DISTINCT ?order) >= ?orders)", "unsupported_syntax"),
        (COUNT_PATTERN.replace("SELECT ?member", "SELECT ?order") + "GROUP BY ?order "
         "HAVING (COUNT(DISTINCT ?order) >= ?orders)", "bad_definition"),
        (COUNT_PATTERN + "GROUP BY ?member HAVING (COUNT(DISTINCT ?order) LIKE ?orders)", "unsupported_syntax"),
        (COUNT_PATTERN + "GROUP BY ?member HAVING (COUNT(DISTINCT ?order) >= ?orders) LIMIT 1", "unsupported_syntax"),
        (COUNT_PATTERN + "GROUP BY ?member HAVING (COUNT(DISTINCT ?member) >= ?orders)", "unbound_variable"),
        (COUNT_PATTERN + "GROUP BY ?member HAVING (COUNT(DISTINCT ?orders) >= ?orders)", "unbound_variable"),
        (COUNT_PATTERN + "GROUP BY ?member HAVING (COUNT(DISTINCT ?unbound) >= ?orders)", "unbound_variable"),
        (COUNT_PATTERN + "GROUP BY ?member HAVING (COUNT(DISTINCT ?order) >= 2)", "unbound_variable"),
    ],
    ids=["group-by-other", "select-other", "operator", "trailing-text", "counts-member", "counts-parameter",
         "counts-unbound", "constant-threshold"],
)  # fmt: skip
def test_a_count_body_the_grammar_cannot_hold_is_refused(text: str, code: str) -> None:
    with pytest.raises(AdmissionError) as caught:
        parse_body(text, "member", {"orders"} if "?orders" in text else set())
    assert caught.value.payload.code == code, caught.value.payload


BIG_ORDERS = {
    **PLACED_ORDERS,
    "name": "big_orders",
    "body": f"SELECT ?member WHERE {{ ?member <{PLACED}> ?order . ?order <{AMOUNT}> ?amount . "
    "FILTER (?amount > ?minAmount) } GROUP BY ?member HAVING (COUNT(DISTINCT ?order) >= ?orders)",
    "parameters": {
        **PLACED_ORDERS["parameters"],
        "minAmount": {"type": "number", "default": 0, "minimum": 0, "maximum": 1000,
                      "binding": {"kind": "literal", "datatype": XSD + "decimal"}},
    },
}  # fmt: skip


def big(operator: str, orders: int, cents: int) -> dict[str, object]:
    params = {"orders": {"operator": operator, "value": orders}, "minAmount": cents / 100}
    return {"segment": "big_orders", "params": params}


@pytest.mark.parametrize(("operator", "orders", "cents"), [("gte", 1, 2500), ("gte", 2, 4000), ("lt", 1, 4000)])
def test_a_filter_in_the_counted_pattern_counts_only_the_rows_it_admits(
    tmp_path: Path, oracle: sqlite3.Connection, operator: str, orders: int, cents: int
) -> None:
    fixture = write_fixture(tmp_path, "COUNTS", extra_segments=(BIG_ORDERS,))
    request = {"segments": [big(operator, orders, cents)], "metrics": ["member_count"]}
    item = compile_measure(*fixture, request)
    guard_measure_query(item.query, item.spec, item.source)
    expected = oracle.execute(
        "SELECT COUNT(*) FROM (SELECT c.id, COUNT(DISTINCT o.id) AS n FROM customers c LEFT JOIN orders o "
        f"ON o.customer = c.id AND o.amount_cents > {cents} GROUP BY c.id) WHERE n {SQL_OPS[operator]} {orders}"
    ).fetchone()[0]
    assert execute_measure(*fixture, request).get("value") == expected
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(item.query.replace(f'"{cents / 100}"', '"1.0"', 1), item.spec, item.source)
    assert caught.value.payload.stage == "guard", caught.value.payload
