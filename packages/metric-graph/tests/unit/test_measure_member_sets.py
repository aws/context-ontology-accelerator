# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Grouped segments on a remote-engine read: each segment is a member set joined once, not an EXISTS per fact row.

A request with segmentGroups takes no anchor, so every segment was a FILTER EXISTS correlated on ?member, which an
engine evaluates once per fact row (P001180: 120 s as EXISTS, under a second as member sets). Each segment is now the
count threshold "at least one match" over its own body: one helper per segment, the same answer as the EXISTS form,
and the guard binds the helper and its bound like any count threshold.
"""

from __future__ import annotations

import re
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import cast

import pytest
from local_graph_fix import local_graph_fix  # noqa: F401 - the fixture
from measure_support import interest
from test_measure_count_threshold import JAZZ_SQL, ROWS, members, paths, placed

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError
from coa_metric_graph.remote_engine import GuardedQuery
from coa_metric_graph.runtime import load_trig
from coa_metric_graph.sparql_parsing import prepared_query

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("local_graph_fix")]

GROUPED = {
    "or-beside-excluded": (
        {
            "segments": [placed("gte", 3, polarity="exclude")],
            "segmentGroups": [{"logic": "OR", "segments": [interest(), placed("gte", 1)]}],
        },
        f"NOT n >= 3 AND ({JAZZ_SQL} OR n >= 1)",
    ),
    "or-of-a-segment-and-none": (
        {
            "segments": [placed("lte", 2)],
            "segmentGroups": [{"logic": "OR", "segments": [interest(), placed("lt", 1)]}],
        },
        f"n <= 2 AND ({JAZZ_SQL} OR n < 1)",
    ),
    "and-groups-under-or": (
        {
            "segmentLogic": "OR",
            "segmentGroups": [
                {"logic": "AND", "segments": [{**interest(), "polarity": "exclude"}, placed("gte", 1)]},
                {"logic": "AND", "segments": [interest(), placed("gte", 2)]},
            ],
        },
        f"(NOT {JAZZ_SQL} AND n >= 1) OR ({JAZZ_SQL} AND n >= 2)",
    ),
}
UNIT = re.compile(r'(COALESCE\(\?c\d+_n, 0\) >= )"1"')


class LocalEngine:
    """An engine that answers the query it is sent on the source's own snapshot, so the member-set text is executed."""

    row_cap = 1000

    def __init__(self) -> None:
        self.sent: list[str] = []

    def select(self, query: GuardedQuery, timeout_seconds: float) -> bytes:
        self.sent.append(query.query)
        dataset = load_trig(query.source.dataset_path)
        try:
            result = dataset.query(prepared_query(query.query, dict(dataset.namespaces())))
            return cast(bytes, result.serialize(format="json"))
        finally:
            dataset.close()


@pytest.fixture(scope="module")
def oracle() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(ROWS)
    return db


@pytest.mark.parametrize("name", sorted(GROUPED))
def test_grouped_segments_are_member_sets_with_the_sql_answer(
    tmp_path: Path, oracle: sqlite3.Connection, name: str
) -> None:
    request, condition = GROUPED[name]
    read = {**request, "metrics": ["member_count"]}
    engine = LocalEngine()
    assert execute_measure(*paths(tmp_path), read, engine=engine).get("value") == members(oracle, condition)
    assert engine.sent and not any("EXISTS" in query for query in engine.sent), engine.sent


def test_a_local_read_keeps_the_exists_form(tmp_path: Path) -> None:
    read = {**GROUPED["or-beside-excluded"][0], "metrics": ["member_count"]}
    assert "EXISTS" in compile_measure(*paths(tmp_path), read).query


@pytest.mark.parametrize("metric", ["member_count", "sum_amount"])
def test_the_guard_refuses_a_member_set_with_another_bound(tmp_path: Path, metric: str) -> None:
    read = {**GROUPED["or-of-a-segment-and-none"][0], "metrics": [metric]}
    item = compile_measure(*paths(tmp_path), read, anchor=True)
    guard_measure_query(item.query, item.spec, item.source)
    tampered = UNIT.sub(r'\g<1>"0"', item.query, count=1)
    assert tampered != item.query, item.query
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(tampered, item.spec, item.source)
    assert caught.value.payload.stage == "guard", caught.value.payload


@pytest.mark.parametrize("outer", ["?v", "?f", "?d"])
def test_the_guard_refuses_a_member_set_joined_on_an_outer_variable(tmp_path: Path, outer: str) -> None:
    """A member set equals its EXISTS only while it shares nothing with the row but ?member; the guard holds that."""
    read = {**GROUPED["or-of-a-segment-and-none"][0], "metrics": ["sum_amount"], "groupBy": [{"field": "region"}]}
    item = compile_measure(*paths(tmp_path), read, anchor=True)
    helper = re.search(r"COUNT\(DISTINCT \?member\) AS (\?c\d+_n)\)", item.query)  # the main side's own helper
    assert helper is not None, item.query
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(item.query.replace(helper.group(1), outer), item.spec, item.source)
    assert caught.value.payload.stage == "guard", caught.value.payload


def sql_answer(db: sqlite3.Connection, metric: str, condition: str, by_region: bool) -> object:
    chosen = f"SELECT id FROM counted WHERE {condition}"
    value = "COUNT(*)" if metric == "member_count" else "SUM(o.amount_cents)"
    rows = (
        f"FROM customers c WHERE c.id IN ({chosen})"
        if metric == "member_count"
        else f"FROM orders o JOIN customers c ON c.id = o.customer WHERE o.customer IN ({chosen})"
    )
    if by_region:
        return {region: total for region, total in db.execute(f"SELECT c.region, {value} {rows} GROUP BY c.region")}
    return db.execute(f"SELECT {value} {rows}").fetchone()[0]


def graph_answer(result: dict[str, object], metric: str) -> object:
    scale = (lambda value: value) if metric == "member_count" else (lambda value: int(Decimal(str(value)) * 100))
    if "groups" in result:
        groups = cast(list[dict[str, object]], result["groups"])
        return {group["key"]: None if group["value"] is None else scale(group["value"]) for group in groups}
    return None if result.get("value") is None else scale(result["value"])


@pytest.mark.parametrize("by_region", [False, True])
@pytest.mark.parametrize("metric", ["member_count", "sum_amount"])
@pytest.mark.parametrize("name", sorted(GROUPED))
def test_member_sets_answer_a_fact_measure_and_a_grouped_read_as_sql_does(
    tmp_path: Path, oracle: sqlite3.Connection, name: str, metric: str, by_region: bool
) -> None:
    """A helper that returned a member twice, or joined on more than ?member, would multiply a sum per group."""
    request, condition = GROUPED[name]
    read = {**request, "metrics": [metric], **({"groupBy": [{"field": "region"}]} if by_region else {})}
    engine = LocalEngine()
    result = execute_measure(*paths(tmp_path), read, engine=engine)
    assert graph_answer(result, metric) == sql_answer(oracle, metric, condition, by_region), result
    assert engine.sent and not any("EXISTS" in query for query in engine.sent), engine.sent


def test_an_engine_read_is_member_sets_whatever_its_anchor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Member sets follow the engine, not the anchor: a read with an engine and anchor=False still sends no EXISTS."""
    from coa_metric_graph import measure_runtime

    real = measure_runtime.compile_measure
    queries: list[str] = []

    def stop_before_the_engine(*args: object, **kwargs: object) -> object:
        queries.append(real(*args, **kwargs).query)  # type: ignore[arg-type]
        raise AdmissionError("execution", "deadline_exhausted", "stop before the engine")

    monkeypatch.setattr(measure_runtime, "compile_measure", stop_before_the_engine)
    read = {**GROUPED["or-beside-excluded"][0], "metrics": ["sum_amount"], "groupBy": [{"field": "region"}]}
    for anchor in (None, False):
        execute_measure(*paths(tmp_path), read, engine=object(), anchor=anchor)  # type: ignore[arg-type]
    assert len(queries) == 2
    assert not any("EXISTS" in query for query in queries), queries
