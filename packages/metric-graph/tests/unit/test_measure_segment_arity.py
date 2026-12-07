# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Segment arity on graph reads: member counts take 1 to the catalog's maxSegments segments, metric
reads 0 to maxSegments; refusals happen before any execution. The default ceiling was raised from 2 (
two) to eight; with maxSegments set to two, three segments still refuse."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import MEASURES, interest, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}


def answer(
    tmp_path: Path, metric: str, segments: list[dict[str, object]], group_by: str | None = None, ceiling: int = 2
) -> dict:
    request: dict[str, object] = {"segments": segments, "metrics": [metric]}
    if group_by is not None:
        request["groupBy"] = [{"field": group_by}]
    catalog = {**copy.deepcopy(MEASURES), "maxSegments": ceiling}
    return execute_measure(*write_fixture(tmp_path, measures=catalog), request)


@pytest.mark.parametrize("group_by", [None, "region"])
@pytest.mark.parametrize("count", [0, 3])
def test_member_counts_refuse_zero_or_three_segments(tmp_path: Path, count: int, group_by: str | None) -> None:
    result = answer(tmp_path, "member_count", [BUYERS, interest(), BUYERS][:count], group_by)  # maxSegments 2
    assert (result["status"], result["stage"], result["code"]) == (
        "refused",
        "request_shape",
        "unsupported_composition",
    )
    assert "query" not in result


@pytest.mark.parametrize("group_by", [None, "region"])
@pytest.mark.parametrize("count", [1, 2])
def test_member_counts_admit_one_or_two_segments(tmp_path: Path, count: int, group_by: str | None) -> None:
    assert answer(tmp_path, "member_count", [BUYERS, interest()][:count], group_by)["status"] == "ok"


@pytest.mark.parametrize(("count", "status"), [(0, "ok"), (2, "ok"), (3, "refused")])
def test_metric_reads_take_zero_to_two_segments(tmp_path: Path, count: int, status: str) -> None:
    result = answer(tmp_path, "sum_amount", [BUYERS, interest(), BUYERS][:count])  # maxSegments 2
    assert result["status"] == status
    if status == "refused":
        assert (result["stage"], result["code"]) == ("request_shape", "unsupported_composition")


@pytest.mark.parametrize(
    ("metric", "group_by"), [("member_count", None), ("member_count", "region"), ("sum_amount", None)]
)
def test_nine_segments_refuse_under_the_default_ceiling(tmp_path: Path, metric: str, group_by: str | None) -> None:
    catalog = copy.deepcopy(MEASURES)
    request: dict[str, object] = {"segments": [BUYERS] * 9, "metrics": [metric]}
    if group_by is not None:
        request["groupBy"] = [{"field": group_by}]
    result = execute_measure(*write_fixture(tmp_path, measures=catalog), request)
    assert (result["status"], result["stage"], result["code"]) == (
        "refused",
        "request_shape",
        "unsupported_composition",
    )
