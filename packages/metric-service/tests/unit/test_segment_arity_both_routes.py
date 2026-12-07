# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The members and count reads' segment arity, alike on both routes.

1 to 8 conditions in one group are admitted; 9 are ``unsupported_composition``; 0 with no filter is
``unsupported_composition`` too, each with 0 answer executions, on the SQL and the SPARQL twin of the affinity
catalog. (0 segments with a filter on the entity's own dimensions is a filter-only cohort, .)
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .test_evaluate_metrics_language_neutral import BODIES, YOUTUBE, _graph, _sql

pytestmark = [
    pytest.mark.unit,
]

REFUSED = {"status": "refused", "code": "unsupported_composition", "answerExecutions": 0}


def _text(read: str, n: int) -> str:
    return json.dumps({**BODIES[read], "segments": [YOUTUBE] * n})


@pytest.mark.parametrize("read", ["count", "members"])
@pytest.mark.parametrize("n", [1, 2, 8])
def test_one_to_eight_conditions_are_answered_alike(tmp_path: Path, read: str, n: int) -> None:
    (_, sql), (_, graph) = _sql(_text(read, n)), _graph(tmp_path, _text(read, n))
    assert sql["status"] == graph["status"] == "ok" and sql.get("value") == graph.get("value"), (sql, graph)


@pytest.mark.parametrize("read", ["count", "members"])
@pytest.mark.parametrize("n", [0, 9])
def test_zero_or_nine_conditions_are_refused_alike_with_nothing_run(tmp_path: Path, read: str, n: int) -> None:
    for _, answer in (_sql(_text(read, n)), _graph(tmp_path, _text(read, n))):
        assert {k: answer.get(k) for k in REFUSED} == REFUSED and answer.get("profileVersion"), answer
