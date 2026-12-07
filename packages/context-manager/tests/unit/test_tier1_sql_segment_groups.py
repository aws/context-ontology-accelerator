# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At tier1's SQL compiler, one level of grouping (segmentGroups), on the affinity demo's SQL catalog.

Each call carries its groups in segmentGroups. Answers run on sqlite over the demo rows (the compiled
Trino SQL transpiled); the expected counts are computed from data.json.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from contextlib import closing

import pytest
import sqlglot
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import compile_read
from coa_serve.tier1.metric_types import ComposeRefusal

from .segment_groups_sql_corpus import AFFINITY_DATA, affinity_catalog, affinity_sql

pytestmark = pytest.mark.unit

_ID = affinity_sql.ID
_TABLES = affinity_sql.tables(AFFINITY_DATA)


def _seg(kind: str, target: str, min_score: float, *, exclude: bool = False) -> dict:
    entry = {"segment": f"{kind}Affinity", "params": {kind: f"{_ID}{kind}/{target}", "minScore": min_score}}
    return {**entry, "polarity": "exclude"} if exclude else entry


def _call(segments: list[dict], groups: list[dict], logic: str = "AND", **more: object) -> dict:
    call = {"entity": "household", "metrics": ["member_count"], "segmentLogic": logic, "segments": segments}
    return {**call, "segmentGroups": groups, **more}


# (YouTube > 0.8 OR sports > 0.5) AND NOT news > 0.5.
Q2 = _call(
    [_seg("genre", "news", 0.5, exclude=True)],
    [{"logic": "OR", "segments": [_seg("app", "youtube", 0.8), _seg("genre", "sports", 0.5)]}],
)


def _serving():
    return dataclasses.replace(affinity_catalog(), serves_segment_groups=True)


def _rows(sql: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(":memory:")) as connection:
        for table, rows in _TABLES.items():
            header, body = rows[0], rows[1:]
            columns = ", ".join(f"{c} {'REAL' if c == 'score' else 'TEXT'}" for c in header)
            connection.execute(f"CREATE TABLE {table} ({columns})")
            connection.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(header))})", body)
        (local,) = sqlglot.transpile(sql, read="trino", write="sqlite")
        return connection.execute(local).fetchall()


def _sql(call: dict) -> str:
    catalog = _serving()
    read = bind_metric_request(call, catalog)
    assert not isinstance(read, ComposeRefusal), read
    compiled = compile_read(read, catalog)
    assert not isinstance(compiled, ComposeRefusal), compiled
    return compiled.sql


def test_c1_q2_is_fifteen_households() -> None:
    sql = _sql(Q2)
    assert _rows(sql) == [(15,)]
    assert " OR " in sql and "NOT EXISTS" in sql


def test_an_exclusion_inside_an_and_group_under_an_or_call() -> None:
    """The note's second served example: (A and not B) or C."""
    call = _call(
        [_seg("genre", "sports", 0.5)],
        [{"logic": "AND", "segments": [_seg("app", "youtube", 0.8), _seg("app", "youtube_tv", 0.8, exclude=True)]}],
        logic="OR",
    )
    assert _rows(_sql(call)) == [(18,)]


def test_a_group_beside_two_top_level_segments() -> None:
    """(YouTube > 0.5 OR sports > 0.5) AND comedy > 0.5 AND NOT news > 0.5."""
    call = _call(
        [_seg("genre", "comedy", 0.5), _seg("genre", "news", 0.5, exclude=True)],
        [{"logic": "OR", "segments": [_seg("app", "youtube", 0.5), _seg("genre", "sports", 0.5)]}],
    )
    assert _rows(_sql(call)) == [(8,)]


def test_a_grouped_count_splits_by_a_dimension() -> None:
    sql = _sql({**Q2, "groupBy": [{"field": "households.dma"}]})
    assert "GROUP BY GROUPING SETS ((f.dma), ())" in sql
    # sqlite has no GROUPING SETS: run the same WHERE grouped by the dimension alone.
    local = (
        sql.replace("GROUPING(f.dma) AS is_total, ", "")
        .replace("GROUP BY GROUPING SETS ((f.dma), ())", "GROUP BY f.dma")
        .replace("ORDER BY is_total DESC, group_key NULLS LAST", "ORDER BY group_key")
    )
    assert _rows(local) == [("Hill Country", 4), ("Lakeside", 5), ("Metro East", 3), ("Metro West", 3)]


def test_the_compiler_refuses_groups_unless_its_catalog_serves_them() -> None:
    refused = bind_metric_request(Q2, dataclasses.replace(affinity_catalog(), serves_segment_groups=False))
    assert isinstance(refused, ComposeRefusal) and refused.detail == "not served: ['segmentGroups']"


def test_tier1_serves_groups_once_its_compiler_does() -> None:
    assert affinity_catalog().serves_segment_groups is True


@pytest.mark.parametrize(
    "call",
    [
        Q2,
        _call(
            [_seg("genre", "sports", 0.5)],
            [{"logic": "AND", "segments": [_seg("app", "youtube", 0.8), _seg("app", "youtube_tv", 0.8, exclude=True)]}],
            logic="OR",
        ),
        _call(
            [],
            [
                {"logic": "OR", "segments": [_seg("app", "youtube", 0.5), _seg("genre", "sports", 0.5)]},
                {"logic": "OR", "segments": [_seg("genre", "comedy", 0.5), _seg("genre", "drama", 0.5)]},
            ],
        ),
    ],
    ids=["or-group-and-not", "and-group-under-or", "two-or-groups"],
)
def test_the_shape_guard_admits_a_grouped_statement_only_where_groups_are_served(call: dict) -> None:
    sql = _sql(call)
    assert measure_shape_error(sql, _serving(), dialect="TRINO") is None
    flat_only = dataclasses.replace(_serving(), serves_segment_groups=False)
    assert measure_shape_error(sql, flat_only, dialect="TRINO") is not None


def test_the_shape_guard_still_refuses_an_exclusion_inside_an_or_group() -> None:
    sql = _sql(Q2)
    wrong = sql.replace(" OR EXISTS (", " OR NOT EXISTS (", 1)
    assert wrong != sql
    assert measure_shape_error(wrong, _serving(), dialect="TRINO") is not None
