# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Segments with typed numeric filters inside FILTER EXISTS (metric-read interested_in: score >= threshold).

Regression: the guard read the EXISTS body from the CompValue mapping (the parse tree, which translation mutates)
instead of the translated attribute, and refused every segment with a FILTER.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import JAZZ, request, write_fixture

from coa_metric_graph.measure_runtime import execute_measure


def interested(threshold: object | None = None) -> dict[str, object]:
    params: dict[str, object] = {"topic": JAZZ}
    if threshold is not None:
        params["threshold"] = threshold
    return {"segment": "interested_in", "params": params}


@pytest.mark.parametrize(
    ("threshold", "metric", "group_by", "expected"),
    [
        (None, "sum_amount", None, "180.00"),
        (0.85, "sum_amount", None, "150.00"),
        (None, "sum_amount", "region", [{"key": "East", "value": "30.00"}, {"key": "West", "value": "150.00"}]),
        (None, "member_count", "region", [{"key": "East", "value": 1}, {"key": "West", "value": 1}]),
    ],
)
def test_threshold_segments_are_admitted_and_filter_witnesses(
    tmp_path: Path, threshold: object, metric: str, group_by: str | None, expected: object
) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    result = execute_measure(metrics, sources, catalog, request(metric, interested(threshold), group_by=group_by))
    assert result["status"] == "ok", result
    assert result["groups" if group_by else "value"] == expected
