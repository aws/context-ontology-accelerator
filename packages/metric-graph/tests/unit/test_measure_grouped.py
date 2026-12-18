# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Grouped graph measure reads in the UNION form: the duplicate checks, missing dimension values (the NULL group),
overflow first and exactly one totals row; grouped-first RDFLib scope leak regression (B1)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from measure_support import BLUES, OPERA, POLICY, REGION, interest, request, write_fixture

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError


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


@pytest.mark.parametrize(
    ("metric", "null"),
    [
        ("sum_amount", "40.00"),
        ("avg_amount", {"avg": "40.00000000", "sum": "40.00", "count": 1}),
        ("min_amount", "40.00"),
        ("max_amount", "40.00"),
        ("order_count", 1),
    ],
)
def test_qualifying_facts_without_a_dimension_value_are_the_null_group(
    tmp_path: Path, metric: str, null: object
) -> None:
    result = outcome(grouped(tmp_path, metric, "MISSING_REGION"))  # C5's order O9 (40.00) has no region
    assert result[0] == "ok" and result[1][-1] == (None, null), result  # last, as SQL's NULLS LAST
    (tmp_path / "fm").mkdir()
    assert result[1][:-1] == outcome(grouped(tmp_path / "fm", metric))[1]  # the keyed groups as without C5


def test_the_ungrouped_read_is_unaffected_by_the_missing_dimension(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path, "MISSING_REGION")
    result = execute_measure(metrics, sources, catalog, request("sum_amount"))
    assert (result["status"], result["value"]) == ("ok", "220.00")


def test_all_qualifying_facts_missing_the_dimension_are_one_null_group(tmp_path: Path) -> None:
    result = grouped(tmp_path, "sum_amount", "ALL_MISSING", interest(BLUES))
    assert outcome(result) == ("ok", [(None, "10.00")])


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
    assert "ORDER BY ?d" in query and query.rstrip().endswith("LIMIT 10")  # max_groups + 2, and the NULL group
    assert "?t_f" in query and "?a_f" in query


def test_dimension_declarations_are_checked_statically(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path, policy={**POLICY, REGION: {"datatypes": []}})
    result = execute_measure(metrics, sources, catalog, request("sum_amount", group_by="region"))
    assert outcome(result) == ("refused", "composition", "fan_out_refused")
    result = execute_measure(metrics, sources, catalog, request("sum_amount", group_by="channel"))
    assert outcome(result) == ("refused", "query_semantics", "undeclared_dimension")


@pytest.mark.parametrize(
    "tamper",
    [
        lambda q: q.replace(f"OPTIONAL {{ ?member <{REGION}> ?d . }}", f"?member <{REGION}> ?d ."),
        lambda q: q.replace(
            f"OPTIONAL {{ ?member <{REGION}> ?d . }}", f"OPTIONAL {{ ?member <{REGION}> ?d . ?d <{REGION}> ?x . }}"
        ),
        lambda q: q.replace("LIMIT 1003", "LIMIT 1002"),
    ],
    ids=["required", "extra-triple", "limit"],
)
def test_the_guard_binds_the_optional_dimension(tmp_path: Path, tamper: Callable[[str], str]) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    item = compile_measure(metrics, sources, catalog, request("sum_amount", group_by="region"))
    query = tamper(item.query)
    assert query != item.query
    with pytest.raises(AdmissionError):
        guard_measure_query(query, item.spec, item.source)


def test_the_null_group_counts_against_max_groups_as_on_sql(tmp_path: Path) -> None:
    for name in ("all", "at", "over"):
        (tmp_path / name).mkdir()
    keyed = len(outcome(grouped(tmp_path / "all", "sum_amount", "MISSING_REGION"))[1]) - 1
    at_bound = grouped(tmp_path / "at", "sum_amount", "MISSING_REGION", max_groups=keyed)
    assert outcome(at_bound) == ("refused", "execution", "row_limit")
    assert outcome(grouped(tmp_path / "over", "sum_amount", "MISSING_REGION", max_groups=keyed + 1))[0] == "ok"
