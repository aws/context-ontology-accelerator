# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SQL measure-shape check: only the compiler's fixed shapes reach the engine.

Every statement the compiler emits passes; each negative mirrors a metric-read SQL guard row
(D-G01s..D-G11s), written over the compiler's own vocabulary, and refuses before execution.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import MEMBER_COUNT, BoundSegment, MetricRead, Op, QueryFilter

from .test_metric_read_sql import CATALOG, JAZZ, P1

pytestmark = pytest.mark.unit

_JAZZ = BoundSegment("interested_in", {"topic": JAZZ, "threshold": 0.5, "evidence": "observed"})
_BUYERS = BoundSegment("buyers")


def _sql(metric: str, *segments: BoundSegment, **kw) -> str:
    compiled = compile_read(MetricRead("customer", metric, segments=segments, **kw), CATALOG)
    assert isinstance(compiled, CompiledRead), compiled
    return compiled.sql


_ADMITTED = {
    "sum": _sql("sum_amount", _JAZZ),
    "avg_grouped": _sql("avg_amount", _JAZZ, group_by="customers.region"),
    "min": _sql("min_amount", _JAZZ, _BUYERS),
    "count_facts_grouped": _sql("order_count", _JAZZ, group_by="orders.channel"),
    "count_distinct": _sql("product_count", _JAZZ),
    "row_filter_and_query_filter": _sql(
        "sum_amount_p1", _BUYERS, filters=(QueryFilter("customers.region", Op.EQ, ("West",)),)
    ),
    "mandatory_exists": _sql("revenue", _JAZZ),
    "member_count": _sql(MEMBER_COUNT, _JAZZ),
    "member_count_grouped": _sql(MEMBER_COUNT, _JAZZ, group_by="customers.region"),
    "entity_base": _sql("customer_credit", _BUYERS),
}

_UNGROUPED = _ADMITTED["sum"]
_GROUPED = _sql("sum_amount", _JAZZ, group_by="customers.region")
_EXISTS = "EXISTS (SELECT 1 FROM suite_d_fm.interests s0 WHERE s0.customer_id = f.customer_id"


@pytest.mark.parametrize("name", sorted(_ADMITTED))
def test_every_compiled_shape_is_admitted(name: str) -> None:
    assert measure_shape_error(_ADMITTED[name], CATALOG) is None


_NEGATIVES = {
    "D-G01s_inner_limit": _UNGROUPED.replace(
        "FROM suite_d_fm.orders f", "FROM (SELECT * FROM suite_d_fm.orders LIMIT 10) f"
    ),
    "D-G02s_union": f"{_UNGROUPED}\nUNION ALL\n{_UNGROUPED}",
    "D-G03s_extra_subquery": _UNGROUPED.replace(
        "COUNT(DISTINCT f.order_id) AS fact_count",
        "COUNT(DISTINCT f.order_id) AS fact_count, (SELECT COUNT(*) FROM suite_d_fm.orders) AS extra",
    ),
    "D-G04s_total_subquery_on_min": _ADMITTED["min"].replace(
        "AS fact_count", "AS fact_count, (SELECT COUNT(DISTINCT order_id) FROM suite_d_fm.orders) AS all_facts"
    ),
    "D-G05s_not_exists": _UNGROUPED.replace("WHERE EXISTS", "WHERE NOT EXISTS"),
    "D-G06s_nested_exists": _UNGROUPED.replace(
        "s0.evidence = 'observed')",
        "s0.evidence = 'observed' AND EXISTS (SELECT 1 FROM suite_d_fm.orders x WHERE x.customer_id = s0.customer_id))",
    ),
    "D-G07s_exists_on_a_non_key": _UNGROUPED.replace(
        "s0.evidence = 'observed')", "s0.evidence = 'observed' AND s0.interest_id = f.order_id)"
    ),
    "D-G08s_aggregate_over_a_non_value": _UNGROUPED.replace(
        "COUNT(f.amount) AS value_count", "COUNT(f.customer_id) AS value_count"
    ),
    "D-G09s_having": _GROUPED.replace("\nORDER BY", "\nHAVING SUM(f.amount) > 0\nORDER BY"),
    "D-G10s_join_outside_a_relationship": _UNGROUPED.replace(
        "FROM suite_d_fm.orders f",
        "FROM suite_d_fm.orders f\nLEFT JOIN suite_d_fm.reach_events r ON r.customer_id = f.customer_id",
    ),
    "D-G10s_inner_join": _GROUPED.replace("LEFT JOIN", "JOIN"),
    "D-G11s_sum_distinct": _UNGROUPED.replace("SUM(f.amount)", "SUM(DISTINCT f.amount)"),
    "avg_distinct": _ADMITTED["avg_grouped"].replace("COUNT(f.amount)", "COUNT(DISTINCT f.amount)"),
    "or_in_where": _UNGROUPED.replace("WHERE EXISTS", "WHERE f.amount > 0 OR EXISTS"),
    "second_correlation_column": _UNGROUPED.replace(
        "s0.customer_id = f.customer_id AND", "s0.customer_id = f.customer_id AND s0.customer_id = f.store_id AND"
    ),
    "window_function": _UNGROUPED.replace("SUM(f.amount) AS sum_value", "SUM(f.amount) OVER () AS sum_value"),
    "cte": f"WITH x AS (SELECT 1)\n{_UNGROUPED}",
    "grouping_without_total_set": _GROUPED.replace("GROUPING SETS ((j0.region), ())", "j0.region"),
    "group_key_differs_from_grouping": _GROUPED.replace("j0.region AS group_key", "j0.customer_id AS group_key"),
    "non_literal_filter_value": _UNGROUPED.replace("s0.score >= 0.5", "s0.score >= f.amount"),
    "function_in_filter": _UNGROUPED.replace("s0.score >= 0.5", "LOWER(s0.evidence) = 'observed'"),
}


@pytest.mark.parametrize("name", sorted(_NEGATIVES))
def test_shapes_outside_the_registry_are_refused(name: str) -> None:
    sql = _NEGATIVES[name]
    assert sql not in _ADMITTED.values(), "the mutation did not apply"
    assert measure_shape_error(sql, CATALOG) is not None


def test_mutations_change_the_text() -> None:
    for name, sql in _NEGATIVES.items():
        assert sql != _UNGROUPED and sql != _GROUPED and sql not in _ADMITTED.values(), name
    assert _EXISTS in _UNGROUPED and P1 not in _UNGROUPED


def test_ordering_by_the_key_expression_is_the_same_shape() -> None:
    # metric-read's admitted grouped row orders by c.region, not the group_key alias.
    by_column = _GROUPED.replace("ORDER BY is_total DESC, group_key", "ORDER BY is_total DESC, j0.region")
    assert by_column != _GROUPED
    assert measure_shape_error(by_column, CATALOG) is None
    by_other = _GROUPED.replace("ORDER BY is_total DESC, group_key", "ORDER BY is_total DESC, j0.customer_id")
    assert measure_shape_error(by_other, CATALOG) is not None


_RED_GUARD = "red: guard gaps"


def test_a_join_along_a_demoted_relationship_is_refused() -> None:
    demoted = tuple(
        dataclasses.replace(r, cardinality=None) if r.name == "orders_to_customers" else r
        for r in CATALOG.relationships
    )
    assert measure_shape_error(_GROUPED, dataclasses.replace(CATALOG, relationships=demoted)) is not None


def test_a_join_on_part_of_a_composite_key_is_refused() -> None:
    composite = tuple(
        dataclasses.replace(r, from_columns=("customer_id", "store_id"), to_columns=("customer_id", "manager_id"))
        if r.name == "orders_to_customers"
        else r
        for r in CATALOG.relationships
    )
    assert measure_shape_error(_GROUPED, dataclasses.replace(CATALOG, relationships=composite)) is not None


@pytest.mark.parametrize("limit", ["LIMIT 3", "LIMIT 1001", "LIMIT 5000"])
def test_a_grouped_limit_other_than_max_groups_plus_two_is_refused(limit: str) -> None:
    assert measure_shape_error(_GROUPED.replace("LIMIT 1002", limit), CATALOG) is not None


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("SUM(f.amount) AS sum_value", "SUM(f.amount) AS fact_count"),
        ("COUNT(*) AS row_count", "COUNT(*) AS fact_count"),
        ("COUNT(DISTINCT f.order_id) AS fact_count", "COUNT(DISTINCT f.order_id) AS row_count"),
    ],
)
def test_cells_must_carry_their_registered_names(old: str, new: str) -> None:
    swapped = _GROUPED.replace(old, new)
    assert swapped != _GROUPED
    assert measure_shape_error(swapped, CATALOG) is not None


def test_an_ungrouped_limit_one_is_still_admitted() -> None:
    assert measure_shape_error(f"{_UNGROUPED}\nLIMIT 1", CATALOG) is None


# --- The five bypasses the guard probes found ---------------------------------------------------

_SEL = (
    "SELECT SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
    " COUNT(DISTINCT f.order_id) AS fact_count FROM suite_d_fm.orders f"
)
_EX = "EXISTS (SELECT 1 FROM suite_d_fm.interests s0 WHERE s0.customer_id = f.customer_id AND s0.topic = 'x')"
_CELLS = (
    "SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
    " COUNT(DISTINCT f.order_id) AS fact_count"
)


def _probe_grouped(key: str, joins: str = "") -> str:
    return (
        f"SELECT GROUPING({key}) AS is_total, {key} AS group_key, {_CELLS} FROM suite_d_fm.orders f {joins}"
        f" WHERE {_EX} GROUP BY GROUPING SETS (({key}), ()) ORDER BY is_total DESC, group_key LIMIT 1002"
    )


_REVIEW_ADMITTED = {
    "ok_ungrouped": f"{_SEL} WHERE {_EX}",
    "ok_grouped_join": _probe_grouped(
        "j0.region", "LEFT JOIN suite_d_fm.customers j0 ON j0.customer_id = f.customer_id"
    ),
}
_REVIEW_BYPASSES = {
    "exists_correlated_on_non_key": f"{_SEL} WHERE EXISTS (SELECT 1 FROM suite_d_fm.interests s0"
    " WHERE s0.interest_id = f.order_id AND s0.topic = 'x')",
    "exists_on_unrelated_table": f"{_SEL} WHERE EXISTS (SELECT 1 FROM suite_d_fm.reach_events s0"
    " WHERE s0.customer_id = f.customer_id)",
    "fact_count_over_non_key": f"{_SEL.replace('COUNT(DISTINCT f.order_id)', 'COUNT(DISTINCT f.customer_id)')}"
    f" WHERE {_EX}",
    "group_by_non_dimension": _probe_grouped("f.amount"),
    "group_by_fact_key": _probe_grouped("f.order_id"),
    **{
        f"grouping_sets_{name}": _probe_grouped("f.channel").replace(
            "GROUP BY GROUPING SETS ((f.channel), ())", f"GROUP BY {group_by}"
        )
        for name, group_by in {
            "with_rollup": "GROUPING SETS ((f.channel), ()), ROLLUP (f.channel)",
            "with_cube": "GROUPING SETS ((f.channel), ()), CUBE (f.region)",
            "after_a_plain_key": "f.region, GROUPING SETS ((f.channel), ())",
            "twice": "GROUPING SETS ((f.channel), ()), GROUPING SETS ((f.region))",
            "with_totals": "GROUPING SETS ((f.channel), ()) WITH TOTALS",
        }.items()
    },
}


@pytest.mark.parametrize("name", sorted(_REVIEW_ADMITTED))
def test_review_controls_stay_admitted(name: str) -> None:
    assert measure_shape_error(_REVIEW_ADMITTED[name], CATALOG) is None


@pytest.mark.parametrize("name", sorted(_REVIEW_BYPASSES))
def test_review_bypasses_are_refused(name: str) -> None:
    assert measure_shape_error(_REVIEW_BYPASSES[name], CATALOG) is not None


def test_the_compiled_grouped_order_puts_a_null_key_after_every_keyed_group() -> None:
    # m-3: on engines that sort NULLs first, a NULL-key group would push a keyed group past the
    # LIMIT and turn an overflow into incomplete_dimension. The compiler spells NULLS LAST.
    assert "ORDER BY is_total DESC, group_key NULLS LAST" in _GROUPED
    assert measure_shape_error(_GROUPED, CATALOG) is None
    assert measure_shape_error(_GROUPED.replace("NULLS LAST", "NULLS FIRST"), CATALOG) is not None


def test_fact_count_over_part_of_a_composite_key_is_refused() -> None:
    # B13: with primary key (order_id, sku), COUNT(DISTINCT f.order_id) under-counts facts and hides duplicates.
    orders = dataclasses.replace(CATALOG.datasets["orders"], primary_key=("order_id", "sku"))
    composite = dataclasses.replace(CATALOG, datasets={**CATALOG.datasets, "orders": orders})
    assert measure_shape_error(_REVIEW_ADMITTED["ok_ungrouped"], composite) is not None
