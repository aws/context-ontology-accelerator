# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The 4 MiB result bound is enforced while the engine result is read (graph measure path): the operation stops
before it builds the full result or its JSON, and the read refuses execution/resource_limit with no partial answer.
An oversized result refuses with resource_limit."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import write_fixture

from coa_metric_graph import measure_models
from coa_metric_graph.measure_operation import real_measure_operation
from coa_metric_graph.measure_runtime import compile_measure, execute_measure

GROUPED = {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"], "groupBy": [{"field": "region"}]}
HUGE = "W" * (4 * 1024 * 1024 + 1)


def huge_region(tmp_path: Path) -> tuple[Path, Path, Path]:
    paths = write_fixture(tmp_path)
    trig = tmp_path / "fm.trig"
    trig.write_text(trig.read_text().replace('"West"', f'"{HUGE}"', 1))
    return paths


def test_the_operation_stops_reading_at_the_byte_bound(tmp_path: Path) -> None:
    paths = huge_region(tmp_path)
    compiled = compile_measure(*paths, GROUPED)
    with pytest.raises(getattr(measure_models, "ResultTooLarge", NotImplementedError)):
        real_measure_operation(str(tmp_path / "fm.trig"), compiled.query)  # type: ignore[union-attr]


def test_an_oversized_result_refuses_resource_limit_without_a_partial_answer(tmp_path: Path) -> None:
    result = execute_measure(*huge_region(tmp_path), GROUPED)
    assert (result["status"], result["stage"], result["code"]) == ("refused", "execution", "resource_limit")
    assert "groups" not in result


def test_control_the_same_read_under_the_bound_answers(tmp_path: Path) -> None:
    result = execute_measure(*write_fixture(tmp_path), GROUPED)
    assert result["status"] == "ok"
