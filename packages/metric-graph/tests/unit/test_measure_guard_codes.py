# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Measure profile codes against the reference metric-read registry: the SUM cell form, scope before shape, update forms
and
authoring-rule violations inside the profile all refuse with stable codes (graph_scope or final_query_shape)."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import request, write_fixture

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure
from coa_metric_graph.models import AdmissionError

SEALED_SUM_CELL = "(SUM(IF(isNumeric(?v), ?v, 0)) AS ?sum)"


def refusal(tmp_path: Path, query_change, metric: str = "sum_amount", group_by: str | None = None) -> tuple[str, str]:
    metrics, sources, catalog = write_fixture(tmp_path)
    item = compile_measure(metrics, sources, catalog, request(metric, group_by=group_by))
    query = query_change(item.query)
    assert query != item.query
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    return caught.value.payload.stage, getattr(caught.value.payload, "pending", caught.value.payload.code)


@pytest.mark.parametrize(("metric", "group_by"), [("sum_amount", None), ("avg_amount", None), ("sum_amount", "region")])
def test_the_sum_cell_is_the_reference_registry_form_and_validity_stays_v5(
    tmp_path: Path, metric: str, group_by: str | None
) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    query = compile_measure(metrics, sources, catalog, request(metric, group_by=group_by)).query
    assert SEALED_SUM_CELL in query
    assert "(SUM(IF(DATATYPE(?v) IN (" in query and "AS ?nonNumeric)" in query


def test_scope_is_checked_before_shape(tmp_path: Path) -> None:
    def other_graph_and_extra_cell(query: str) -> str:
        return query.replace("fm/graph>", "fm/other>").replace("(COUNT(?v) AS ?n)", "(COUNT(?f) AS ?n)")

    assert refusal(tmp_path, other_graph_and_extra_cell) == ("guard", "graph_scope")


@pytest.mark.parametrize(
    "text",
    [
        "INSERT DATA { GRAPH <https://example.test/fm/graph> { <urn:a> <urn:b> <urn:c> } }",
        "CLEAR GRAPH <https://example.test/fm/graph>",
        "LOAD <https://example.test/elsewhere>",
    ],
)
def test_update_forms_refuse_with_the_profile_code(tmp_path: Path, text: str) -> None:
    assert refusal(tmp_path, lambda _query: text) == ("guard", "final_query_shape")


def test_an_unconnected_triple_in_a_total_refuses_with_the_profile_code(tmp_path: Path) -> None:
    def unconnected(query: str) -> str:
        marker = "AS ?allInvalid) WHERE { GRAPH <https://example.test/fm/graph> { "
        return query.replace(marker, marker + "?x <https://example.test/fm/schema/placed> ?y . ")

    assert refusal(tmp_path, unconnected, "member_count", "region") == ("guard", "final_query_shape")
