# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Grouped graph measure reads in the UNION form: the duplicate checks, missing dimension values, overflow first
and exactly one totals row; grouped-first RDFLib scope leak regression (B1)."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import BLUES, OPERA, POLICY, REGION, interest, request, write_fixture

from coa_metric_graph.measure_runtime import compile_measure, execute_measure


def grouped(tmp_path: Path, metric: str, variant: str = "FM", *segments: dict[str, object], **fixture: object) -> dict:
    metrics, sources, catalog = write_fixture(tmp_path, variant, **fixture)  # type: ignore[arg-type]
    return execute_measure(metrics, sources, catalog, request(metric, *segments, group_by="region"))


def outcome(result: dict) -> tuple[object, ...]:
    if result["status"] == "refused":
        return ("refused", result["stage"], result["code"])
    return ("ok", [(group["key"], group["value"]) for group in result["groups"]])


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        ("sum_amount", [("East", "30.00"), ("West", "150.00")]),
        (
            "avg_amount",
            [
                ("East", {"avg": "30.00000000", "sum": "30.00", "count": 1}),
                ("West", {"avg": "75.00000000", "sum": "150.00", "count": 2}),
            ],
        ),
        ("min_amount", [("East", "30.00"), ("West", "50.00")]),
        ("max_amount", [("East", "30.00"), ("West", "100.00")]),
        ("order_count", [("East", 2), ("West", 2)]),
    ],
)
def test_jazz_by_region_is_answered_in_key_order_from_one_statement(
    tmp_path: Path, metric: str, expected: list[tuple[str, object]]
) -> None:
    assert outcome(grouped(tmp_path, metric)) == ("ok", expected)


def test_buyers_sum_by_region_over_many_to_one(tmp_path: Path) -> None:
    assert outcome(grouped(tmp_path, "sum_amount", "FM", {"segment": "buyers"})) == (
        "ok",
        [("East", "30.00"), ("West", "170.00")],
    )


@pytest.mark.parametrize(
    ("variant", "metric", "expected"),
    [
        ("SHARED_ORDER", "sum_amount", ("refused", "execution", "fan_out_detected")),
        ("SHARED_ORDER", "avg_amount", ("refused", "execution", "fan_out_detected")),
        ("SHARED_ORDER", "min_amount", ("ok", [("East", "30.00"), ("West", "50.00")])),
        ("SHARED_ORDER", "max_amount", ("ok", [("East", "100.00"), ("West", "100.00")])),
        ("TWO_AMOUNTS", "sum_amount", ("refused", "execution", "fan_out_detected")),
        ("TWO_AMOUNTS", "min_amount", ("refused", "execution", "fan_out_detected")),
        ("MULTI_REGION", "sum_amount", ("refused", "execution", "fan_out_detected")),
        ("MULTI_REGION", "avg_amount", ("refused", "execution", "fan_out_detected")),
        ("NON_NUMERIC", "sum_amount", ("refused", "execution", "invalid_measure_value")),
    ],
)
def test_duplicate_checks_within_and_across_groups(
    tmp_path: Path, variant: str, metric: str, expected: tuple[object, ...]
) -> None:
    assert outcome(grouped(tmp_path, metric, variant)) == expected


@pytest.mark.parametrize("metric", ["sum_amount", "avg_amount", "min_amount", "max_amount", "order_count"])
def test_a_qualifying_fact_without_a_dimension_value_refuses_incomplete_dimension(tmp_path: Path, metric: str) -> None:
    assert outcome(grouped(tmp_path, metric, "MISSING_REGION")) == ("refused", "execution", "incomplete_dimension")


def test_the_ungrouped_read_is_unaffected_by_the_missing_dimension(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path, "MISSING_REGION")
    result = execute_measure(metrics, sources, catalog, request("sum_amount"))
    assert (result["status"], result["value"]) == ("ok", "220.00")


def test_all_qualifying_facts_missing_the_dimension_still_refuses(tmp_path: Path) -> None:
    result = grouped(tmp_path, "sum_amount", "ALL_MISSING", interest(BLUES))
    assert outcome(result) == ("refused", "execution", "incomplete_dimension")


def test_an_empty_cohort_has_no_groups(tmp_path: Path) -> None:
    assert outcome(grouped(tmp_path, "sum_amount", "FM", interest(OPERA))) == ("ok", [])


def test_group_overflow_refuses_row_limit_before_any_duplicate_check(tmp_path: Path) -> None:
    assert outcome(grouped(tmp_path, "sum_amount", "MULTI_REGION", max_groups=1)) == (
        "refused",
        "execution",
        "row_limit",
    )


def test_compiled_grouped_read_is_the_union_form_with_totals_first_and_n_plus_two_limit(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path, max_groups=7)
    query = compile_measure(metrics, sources, catalog, request("sum_amount", group_by="region")).query
    assert query.count("UNION") == 1 and query.count("SELECT") == 4
    assert query.index("?allFacts") < query.index("UNION") < query.index("GROUP BY ?d")
    assert "ORDER BY ?d" in query and query.rstrip().endswith("LIMIT 9")
    assert "?t_f" in query and "?a_f" in query


def test_dimension_declarations_are_checked_statically(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path, policy={**POLICY, REGION: {"datatypes": []}})
    result = execute_measure(metrics, sources, catalog, request("sum_amount", group_by="region"))
    assert outcome(result) == ("refused", "composition", "fan_out_refused")
    result = execute_measure(metrics, sources, catalog, request("sum_amount", group_by="channel"))
    assert outcome(result) == ("refused", "query_semantics", "undeclared_dimension")
