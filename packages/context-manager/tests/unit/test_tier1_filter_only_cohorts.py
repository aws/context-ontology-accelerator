# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The filter contract: filter-only cohorts, and members reads compiled from the count read, executed.

A count read, or the members read of the same request, may have zero segments when it has at least one
filter on the entity's own dimensions (the governed entity's ``dimensions``). With zero segments and only
filters off the entity it is ``unsupported_composition``, as with no segment and no filter. ``compile_members``
selects ``DISTINCT`` the entity key under exactly the count read's FROM and WHERE, so a members read answers
the members its count counts. The hand data: C1 West scores 0.9, C2 East 0.2, C3 North has no interest row,
C4 has no region and scores 0.7, C5 West has no interest row.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from decimal import Decimal

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_serve.tier1 import measure_sql
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.governed_catalog import measure_catalog
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import ComposeRefusal, MeasureCatalog, MetricRead, RefusalReason

from .test_governed_measure_catalog import _dataset

pytestmark = pytest.mark.unit

_CUSTOMERS = [("C1", "West"), ("C2", "East"), ("C3", "North"), ("C4", None), ("C5", "West")]
_INTERESTS = [("I1", "C1", "0.9"), ("I2", "C2", "0.2"), ("I4", "C4", "0.7")]


def _governed() -> MeasureCatalog:
    catalog = Catalog()
    catalog.register_source("N1", Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    region = {"name": "region", "datatype": "string", "dimension": True, "filterable": True}
    tier = {"name": "tier", "datatype": "string", "filterable": True}
    band = {"name": "band", "datatype": "string", "dimension": True}  # an entity dimension not marked filterable
    catalog.create_dataset("N1", _dataset("customers", "customer_id", region, tier, band))
    catalog.create_dataset(
        "N1",
        _dataset(
            "interests",
            "interest_id",
            {"name": "customer_id", "datatype": "string"},
            {"name": "score", "datatype": "decimal"},
        ),
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "i2c",
            "from": "interests",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["customer_id"],
            "toColumns": ["customer_id"],
        },
    )
    catalog.create_entity(
        "N1",
        {
            "name": "customer",
            "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]},
            "dimensions": ["customers.region", "customers.band"],
        },
    )
    threshold = {
        "name": "threshold",
        "type": "number",
        "minimum": "0",
        "maximum": "1",
        "operator": ">=",
        "operatorOverride": True,
    }
    catalog.create_segment(
        "N1",
        {
            "name": "scored",
            "scope": {"dataset": "interests"},
            "parameters": [threshold],
            "absence": "no_row_or_edge",
            "body": {"sql": {"predicate": "score >= :threshold"}},
        },
    )
    return measure_catalog(catalog, "N1")


@pytest.fixture(scope="module")
def db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH ':memory:' AS shop")
    conn.execute("CREATE TABLE shop.customers (customer_id TEXT PRIMARY KEY, region TEXT, tier TEXT, band TEXT)")
    conn.execute("CREATE TABLE shop.interests (interest_id TEXT PRIMARY KEY, customer_id TEXT, score NUMERIC)")
    conn.executemany("INSERT INTO shop.customers VALUES (?, ?, 'gold', 'b1')", _CUSTOMERS)
    conn.executemany("INSERT INTO shop.interests VALUES (?, ?, CAST(? AS NUMERIC))", _INTERESTS)
    yield conn
    conn.close()


def _region(operator: str, *values: str) -> dict:
    return {"dimension": "customers.region", "operator": operator, "values": list(values)}


def _count_request(*filters: dict, segments: list | None = None) -> dict:
    request = {"entity": "customer", "read": "count", "filters": list(filters)}
    return request | ({"segments": segments} if segments else {})


def _bound(request: dict) -> tuple[MetricRead, MeasureCatalog]:
    catalog = _governed()
    read = bind_metric_request(request, catalog)
    assert isinstance(read, MetricRead), read
    return read, catalog


def _count(db: sqlite3.Connection, request: dict) -> int:
    read, catalog = _bound(request)
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead), compiled
    assert measure_shape_error(compiled.sql, catalog) is None, compiled.sql
    return db.execute(compiled.sql).fetchone()[0]


def _members_sql(request: dict) -> tuple[str, MeasureCatalog]:
    read, catalog = _bound(request)
    compiled = measure_sql.compile_members(read, catalog)
    assert isinstance(compiled, CompiledRead), compiled
    return compiled.sql, catalog


def _members(db: sqlite3.Connection, request: dict) -> list[str]:
    sql, catalog = _members_sql(request)
    assert measure_shape_error(sql, catalog) is None, sql
    return sorted(r[0] for r in db.execute(sql) if r[0] is not None)


_SCORED = [{"segment": "scored", "params": {"threshold": Decimal("0.5")}}]
_CASES = {
    "equals_two": (_count_request(_region("equals", "West", "East")), ["C1", "C2", "C5"]),
    "equals_one": (_count_request(_region("equals", "North")), ["C3"]),
    "not_equals_two": (_count_request(_region("notEquals", "West", "East")), ["C3"]),  # NULL is no value: C4 is out
    "segment_and_filter": (_count_request(_region("equals", "West", "North"), segments=_SCORED), ["C1"]),
    "segment_and_not_equals": (_count_request(_region("notEquals", "West"), segments=_SCORED), []),
}


@pytest.mark.parametrize(
    ("request_", "expected"),
    _CASES.values(),
    ids=_CASES.keys(),
)
def test_a_filter_only_or_mixed_count_counts_the_hand_members(
    db: sqlite3.Connection, request_: dict, expected: list[str]
) -> None:
    assert _count(db, request_) == len(expected)


@pytest.mark.parametrize(("request_", "expected"), _CASES.values(), ids=_CASES.keys())
def test_the_members_read_lists_exactly_the_members_its_count_counts(
    db: sqlite3.Connection, request_: dict, expected: list[str]
) -> None:
    assert _members(db, request_) == expected


def test_a_filter_only_count_has_no_exists() -> None:
    read, catalog = _bound(_count_request(_region("equals", "West", "East")))
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead) and "EXISTS" not in compiled.sql, compiled
    assert "f.region IN ('West', 'East')" in compiled.sql


@pytest.mark.parametrize(
    "request_",
    [
        {"entity": "customer", "read": "count"},
        _count_request({"dimension": "customers.tier", "operator": "equals", "values": ["gold"]}),
    ],
    ids=["no_segment_no_filter", "only_filters_off_the_entity"],
)
def test_without_a_filter_on_the_entity_a_segment_free_count_is_refused(request_: dict) -> None:
    read = bind_metric_request(request_, _governed())
    assert isinstance(read, ComposeRefusal) and read.reason is RefusalReason.UNSUPPORTED_COMPOSITION, read


# --- the guard registers the members shape and nothing more -------------------------------


def _admitted_members() -> tuple[str, MeasureCatalog]:
    return _members_sql(_count_request(_region("equals", "West", "East")))


def test_the_members_shape_is_select_distinct_key_as_member() -> None:
    sql, catalog = _admitted_members()
    assert sql.startswith("SELECT DISTINCT f.customer_id AS member\nFROM shop.customers f\nWHERE "), sql
    assert measure_shape_error(sql, catalog) is None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("SELECT DISTINCT f.customer_id AS member", "SELECT DISTINCT f.customer_id AS member, f.tier AS t"),
        ("SELECT DISTINCT f.customer_id AS member", "SELECT DISTINCT f.region AS member"),
        ("SELECT DISTINCT f.customer_id AS member", "SELECT f.customer_id AS member"),
        ("SELECT DISTINCT f.customer_id AS member", "SELECT DISTINCT f.customer_id AS id"),
        ("f.region IN ('West', 'East')", "f.region IN ('West', 'East') LIMIT 1"),
        ("f.region IN ('West', 'East')", "f.region IN ('West', 'East') GROUP BY f.customer_id"),
        ("f.region IN ('West', 'East')", "f.region IN ('West', 'East') ORDER BY member"),
    ],
    ids=["extra_column", "not_the_key", "no_distinct", "other_alias", "limit", "group_by", "order_by"],
)
def test_the_guard_refuses_a_tampered_members_statement(old: str, new: str) -> None:
    sql, catalog = _admitted_members()
    assert old in sql
    assert measure_shape_error(sql.replace(old, new), catalog) is not None


def test_a_members_statement_without_a_where_is_refused() -> None:
    sql, catalog = _admitted_members()
    bare = sql[: sql.index("\nWHERE ")]
    assert bare.endswith("FROM shop.customers f") and measure_shape_error(bare, catalog) is not None


# Additional filter-only forms.


def test_a_filter_only_count_in_todays_seam_form(db: sqlite3.Connection) -> None:
    assert _count(db, _count_request({"field": "customers.region", "op": "eq", "value": "West"})) == 2


@pytest.mark.parametrize("segments", [None, _SCORED], ids=["segment_free", "with_a_segment"])
def test_an_entity_dimension_not_marked_filterable_is_undeclared_filter(segments: list | None) -> None:
    # every layer and every read; only a field declared filterable may be filtered
    band = {"dimension": "customers.band", "operator": "equals", "values": ["b1"]}
    refused = bind_metric_request(_count_request(band, segments=segments), _governed())
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNDECLARED_FILTER, refused
