# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Relationship registration probes: early warning only.

A probe that finds a functional predicate with two objects (or an inverse-functional one with two subjects) demotes
that declaration, so the read refuses fan_out_refused at composition; a passing probe never removes the query-time
duplicate cells, so a duplicate loaded after registration still refuses fan_out_detected at execution."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import AMOUNT, PLACED, request, write_fixture

from coa_metric_graph.measure_runtime import compile_measure, execute_measure, register_measures


@pytest.mark.parametrize(("variant", "predicate"), [("TWO_AMOUNTS", AMOUNT), ("SHARED_ORDER", PLACED)])
def test_a_failing_probe_demotes_the_declaration(tmp_path: Path, variant: str, predicate: str) -> None:
    metrics, sources, catalog = write_fixture(tmp_path, variant)
    registration = register_measures(metrics, sources, catalog)
    assert predicate in {warning.predicate for warning in registration.warnings}
    result = execute_measure(
        metrics,
        sources,
        catalog,
        request("sum_amount", {"segment": "buyers"}, group_by="region"),
        registration=registration,
    )
    assert (result["status"], result["stage"], result["code"]) == ("refused", "composition", "fan_out_refused")


def test_a_passing_probe_keeps_the_query_time_cells(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    registration = register_measures(metrics, sources, catalog)
    assert registration.warnings == ()
    query = compile_measure(metrics, sources, catalog, request("sum_amount"), registration=registration).query
    assert "(COUNT(*) AS ?rows)" in query and "(COUNT(DISTINCT ?f) AS ?facts)" in query


def test_a_duplicate_loaded_after_a_passing_probe_is_detected_at_execution(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    registration = register_measures(metrics, sources, catalog)
    write_fixture(tmp_path, "SHARED_ORDER")  # the duplicate arrives after registration
    result = execute_measure(metrics, sources, catalog, request("sum_amount"), registration=registration)
    assert (result["status"], result["stage"], result["code"]) == ("refused", "execution", "fan_out_detected")
