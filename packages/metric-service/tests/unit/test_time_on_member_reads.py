# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A members or count read (profile v1) that carries a time range or a time grain is refused, typed, with
0 answer executions, and with the same code on the SQL and the SPARQL twin of the affinity catalog.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from .refusal_words import ANY_REASON
from .test_evaluate_metrics_language_neutral import BODIES, _graph, _sql

pytestmark = [
    pytest.mark.unit,
]

TIME: dict[str, dict[str, Any]] = {
    "absolute_range": {"timeRange": {"start": "2026-01-01", "end": "2026-02-01"}},
    "relative_range": {"timeRange": {"period": "last_quarter"}},
    "grain": {"groupBy": [{"field": "housemates.dma", "grain": "MONTH"}]},
}
EXPECTED = {
    ("count", "absolute_range"): "time_not_queryable",
    ("count", "relative_range"): "time_not_queryable",
    ("count", "grain"): "unsupported_feature",
    ("members", "absolute_range"): "unsupported_feature",
    ("members", "relative_range"): "unsupported_feature",
    ("members", "grain"): "unsupported_feature",
}


@pytest.mark.parametrize(("read", "time"), sorted(EXPECTED))
def test_a_member_read_with_time_is_refused_alike_on_both_routes(tmp_path: Path, read: str, time: str) -> None:
    text = json.dumps({**BODIES[read], **TIME[time]})
    for status, answer in (_sql(text), _graph(tmp_path, text)):
        assert status == 200 and answer == {
            "status": "refused",
            "code": EXPECTED[(read, time)],
            "message": ANY_REASON,
            "answerExecutions": 0,
        }, answer


@pytest.mark.parametrize("read", ["count", "members"])
def test_without_time_the_same_reads_are_answered(tmp_path: Path, read: str) -> None:
    text = json.dumps(BODIES[read])
    assert [answer["status"] for _, answer in (_sql(text), _graph(tmp_path, text))] == ["ok", "ok"]
