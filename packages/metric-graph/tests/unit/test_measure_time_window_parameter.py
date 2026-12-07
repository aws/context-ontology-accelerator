# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""TIME_WINDOW parameters stay refused: a segment that declares one is refused when the catalog loads, so no
graph read can use it; time constraints exist only as timeRange on a declared time dimension."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import AFFINITY, SEGMENTS, write_fixture

from coa_metric_graph.measure_runtime import execute_measure


@pytest.mark.parametrize("kind", ["time_window", "TIME_WINDOW"])
def test_a_time_window_parameter_is_refused_at_load(tmp_path: Path, kind: str) -> None:
    windowed = copy.deepcopy(SEGMENTS[0])
    windowed.update(name="recent", body=f"?member <{AFFINITY}> ?helper .", parameters={"window": {"type": kind}})
    metrics, sources, catalog = write_fixture(tmp_path, extra_segments=(windowed,))
    result = execute_measure(
        metrics, sources, catalog, {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"]}
    )
    assert (result["status"], result["stage"]) == ("refused", "definition")
