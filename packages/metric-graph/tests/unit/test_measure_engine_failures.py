# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Execution returns typed failures instead of untyped exceptions. A ragged result row is malformed (malformed_result);
an engine failure is a typed execution refusal (engine_error, engine failure)."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import request, write_fixture

from coa_metric_graph.measure_models import MeasureCell, MeasureRows
from coa_metric_graph.measure_runtime import execute_measure

ONE = MeasureCell(kind="literal", value="1")
UNGROUPED = ("sum", "n", "rows", "facts", "nonNumeric", "invalid")
GROUPED = ("d", *UNGROUPED, "allFacts", "anyFacts", "anyInvalid")


@pytest.mark.parametrize(
    ("columns", "rows", "group_by"),
    [(UNGROUPED, ((ONE,) * 5,), None), (GROUPED, ((ONE,) * 4,), "region"), (UNGROUPED, ((ONE,) * 7,), None)],
)
def test_a_ragged_row_is_malformed(tmp_path: Path, columns: tuple, rows: tuple, group_by: str | None) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)

    def injected(path: str, query: str) -> MeasureRows:
        return MeasureRows.model_construct(columns=columns, rows=rows)

    result = execute_measure(metrics, sources, catalog, request("sum_amount", group_by=group_by), operation=injected)
    assert (result["status"], result["code"]) == ("malformed", "malformed_result")


@pytest.mark.parametrize("error", [RuntimeError("engine down"), TypeError("unsupported operand")])
def test_an_engine_failure_is_a_typed_execution_refusal(tmp_path: Path, error: Exception) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)

    def failing(path: str, query: str) -> MeasureRows:
        raise error

    result = execute_measure(metrics, sources, catalog, request("sum_amount"), operation=failing)
    assert (result["status"], result["stage"], result["code"]) == ("refused", "execution", "engine_error")
