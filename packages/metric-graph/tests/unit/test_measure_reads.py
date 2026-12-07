# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Ungrouped graph measure reads: G-A fact grain, FILTER EXISTS segments, duplicate/validity/identity cells, the
empty-input rule, exact AVG in COA and static fan-out checks from source policy."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import AMOUNT, BLUES, OPERA, PLACED, POLICY, XSD, interest, request, write_fixture

from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import QueryRows
from coa_metric_graph.runtime import real_query_operation  # noqa: F401  (members/count path stays importable)


def run(tmp_path: Path, metric: str, variant: str = "FM", *segments: dict[str, object], **fixture: object) -> dict:
    metrics, sources, catalog = write_fixture(tmp_path, variant, **fixture)  # type: ignore[arg-type]
    return execute_measure(metrics, sources, catalog, request(metric, *segments))


def outcome(result: dict) -> tuple[object, ...]:
    if result["status"] == "refused":
        return ("refused", result["stage"], result["code"])
    return ("ok", result["value"])


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        ("sum_amount", "180.00"),
        ("avg_amount", {"avg": "60.00000000", "sum": "180.00", "count": 3}),
        ("avg_amount_s2", {"avg": "60.00", "sum": "180.00", "count": 3}),
        ("min_amount", "30.00"),
        ("max_amount", "100.00"),
        ("order_count", 4),
        ("product_count", 2),
        ("min_weight", "0.125"),
        ("max_weight", "2.25"),
    ],
)
def test_jazz_fans_measures_are_fact_grain_and_never_double_count_witnesses(
    tmp_path: Path, metric: str, expected: object
) -> None:
    assert outcome(run(tmp_path, metric)) == ("ok", expected)


def test_buyers_sum_counts_every_order_once(tmp_path: Path) -> None:
    assert outcome(run(tmp_path, "sum_amount", "FM", {"segment": "buyers"})) == ("ok", "200.00")


def test_avg_is_exact_sum_over_count_at_input_scale_plus_six(tmp_path: Path) -> None:
    result = run(tmp_path, "avg_amount", "AVG_ROUNDING", interest(BLUES))
    assert outcome(result) == ("ok", {"avg": "10.00333333", "sum": "30.01", "count": 3})


@pytest.mark.parametrize("variant", ["SHARED_ORDER", "TWO_AMOUNTS"])
@pytest.mark.parametrize("metric", ["sum_amount", "avg_amount", "min_amount", "max_amount"])
def test_duplicate_paths_and_double_values_refuse_fan_out_detected(tmp_path: Path, variant: str, metric: str) -> None:
    assert outcome(run(tmp_path, metric, variant)) == ("refused", "execution", "fan_out_detected")


@pytest.mark.parametrize("variant", ["SHARED_ORDER", "TWO_AMOUNTS", "NON_NUMERIC"])
def test_count_of_facts_is_exempt_from_duplicate_checks(tmp_path: Path, variant: str) -> None:
    expected = 5 if variant == "NON_NUMERIC" else 4
    assert outcome(run(tmp_path, "order_count", variant)) == ("ok", expected)


def test_count_distinct_key_is_exempt_from_duplicate_checks(tmp_path: Path) -> None:
    assert outcome(run(tmp_path, "product_count", "SHARED_ORDER")) == ("ok", 2)


@pytest.mark.parametrize("variant", ["NON_NUMERIC", "ILL_TYPED"])
@pytest.mark.parametrize("metric", ["sum_amount", "avg_amount", "min_amount", "max_amount"])
def test_invalid_values_refuse_invalid_measure_value(tmp_path: Path, variant: str, metric: str) -> None:
    assert outcome(run(tmp_path, metric, variant)) == ("refused", "execution", "invalid_measure_value")


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        ("sum_amount", None),
        ("avg_amount", {"avg": None, "sum": None, "count": 0}),
        ("min_amount", None),
        ("max_amount", None),
        ("order_count", 0),
        ("product_count", 0),
    ],
)
def test_empty_input_is_null_for_value_aggregates_and_zero_for_counts(
    tmp_path: Path, metric: str, expected: object
) -> None:
    assert outcome(run(tmp_path, metric, "FM", interest(OPERA))) == ("ok", expected)


def test_a_non_iri_member_refuses_invalid_member(tmp_path: Path) -> None:
    assert outcome(run(tmp_path, "sum_amount", "BNODE_MEMBER")) == ("refused", "execution", "invalid_member")


@pytest.mark.parametrize(
    ("policy_change", "metric", "code"),
    [
        ({PLACED: {}}, "sum_amount", "fan_out_refused"),
        ({AMOUNT: {"datatypes": [XSD + "decimal"]}}, "sum_amount", "fan_out_refused"),
        ({AMOUNT: {"functional": True}}, "sum_amount", "missing_declaration"),
        ({}, "sku_count", "missing_declaration"),
        ({}, "sum_weight", "inexact_measure_type"),
        ({}, "avg_weight", "inexact_measure_type"),
    ],
)
def test_static_declaration_checks_refuse_at_composition_with_no_execution(
    tmp_path: Path, policy_change: dict, metric: str, code: str
) -> None:
    calls: list[str] = []

    def counting(path: str, query: str) -> QueryRows:  # pragma: no cover - must not run
        calls.append(query)
        raise AssertionError("no execution expected")

    metrics, sources, catalog = write_fixture(tmp_path, policy={**POLICY, **policy_change})
    result = execute_measure(metrics, sources, catalog, request(metric), operation=counting)
    assert outcome(result) == ("refused", "composition", code)
    assert calls == []
    assert "pending" not in result


def test_compiled_read_is_one_g_a_statement_with_exists_segments_and_pinned_cells(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    compiled = compile_measure(metrics, sources, catalog, request("sum_amount", interest(), {"segment": "buyers"}))
    query = compiled.query
    assert query.count("FILTER EXISTS") == 2
    assert query.count("SELECT") == 1
    assert "(COUNT(*) AS ?rows)" in query and "(COUNT(DISTINCT ?f) AS ?facts)" in query
    assert f'DATATYPE(?v) IN (<{XSD}decimal>) && REGEX(STR(?v), "^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$")' in query
    assert "(SUM(IF(isIRI(?member), 0, 1)) AS ?invalid)" in query
    assert query.rstrip().endswith("LIMIT 1")


@pytest.mark.parametrize(
    ("change", "code"),
    [({"unexpected": 1}, "undeclared_field"), ({"metrics": ["no_such_measure"]}, "unknown_metric")],
)
def test_request_shape_and_reference_refusals(tmp_path: Path, change: dict, code: str) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    result = execute_measure(metrics, sources, catalog, {**request("sum_amount"), **change})
    assert result["status"] == "refused" and result["code"] == code
