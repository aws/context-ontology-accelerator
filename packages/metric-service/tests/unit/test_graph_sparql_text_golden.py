# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The exact SPARQL EvaluateMetrics runs for the affinity graph demo, against a golden recorded before the
data model change.

The world is the graph demo (coa-native-1-affinity-graph-demo's workspace) with the T1A seed, on a local SPARQL
store behind the real routes. The calls are every call of fixtures/affinity_demo/EXPECTED.json (as a members read
and as a member count), the segmentGroups grouped call (alone and by DMA) and the T1A questions. Each answer's
``query`` must byte-equal the golden, and the answer itself must be the golden's.

Without the golden file the run records it from the tree it runs on (and the coverage test fails until the next run);
it was recorded before the converged data model.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from . import h2_recorder as h2
from .test_graph_route_segment_groups import Q2_WIRE

pytestmark = [pytest.mark.unit]

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GOLDEN = FIXTURES / "graph_sparql_golden" / "affinity-graph-demo.json"
EXPECTED = json.loads((FIXTURES / "affinity_demo" / "EXPECTED.json").read_text())["calls"]


def _calls() -> dict[str, dict[str, Any]]:
    calls: dict[str, dict[str, Any]] = {}
    for name, item in EXPECTED.items():
        request = {"entity": "household", **item["request"]}
        calls[f"members/{name}"] = request
        count = {k: v for k, v in request.items() if k not in ("read", "maxMembers")}
        calls[f"count/{name}"] = {**count, "metrics": ["member_count"]}
    calls["q2/count"] = copy.deepcopy(Q2_WIRE)
    calls["q2/by-dma"] = {**copy.deepcopy(Q2_WIRE), "groupBy": [{"field": "households.dma"}]}
    for i, question in enumerate(json.loads(h2.gc.T1A.read_text())["questions"]):
        calls[f"t1a/{i}-{question['call']['metrics'][0]}"] = question["call"]
    return calls


def _answers() -> dict[str, dict[str, Any]]:
    with h2.built("graph-aggregates"):
        return {name: h2._send("POST", h2.EVALUATE, copy.deepcopy(call)) for name, call in _calls().items()}


_OBSERVED: dict[str, dict[str, Any]] = {}


@pytest.fixture
def answers() -> dict[str, dict[str, Any]]:
    """Every call's answer, computed once (under the first test's function fixtures)."""
    if not _OBSERVED:
        _OBSERVED.update(_answers())
        if not GOLDEN.exists():
            GOLDEN.parent.mkdir(exist_ok=True)
            GOLDEN.write_text(json.dumps(_OBSERVED, indent=1, sort_keys=True) + "\n")
    return _OBSERVED


GOLDEN_ANSWERS: dict[str, dict[str, Any]] = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}


def test_the_golden_covers_every_call_and_each_executed_call_has_a_query(answers: dict[str, dict[str, Any]]) -> None:
    assert sorted(GOLDEN_ANSWERS) == sorted(answers) == sorted(_calls())
    executed = [n for n, a in GOLDEN_ANSWERS.items() if a["body"].get("answerExecutions")]
    assert len(executed) >= len(GOLDEN_ANSWERS) - 2, executed  # only EXPECTED's refused call runs nothing
    assert all(isinstance(GOLDEN_ANSWERS[n]["body"].get("query"), str) for n in executed)


@pytest.mark.parametrize("name", sorted(GOLDEN_ANSWERS))
def test_the_sparql_text_byte_equals_the_golden(answers: dict[str, dict[str, Any]], name: str) -> None:
    assert answers[name]["body"].get("query") == GOLDEN_ANSWERS[name]["body"].get("query")


@pytest.mark.parametrize("name", sorted(GOLDEN_ANSWERS))
def test_the_answer_equals_the_golden(answers: dict[str, dict[str, Any]], name: str) -> None:
    assert answers[name] == GOLDEN_ANSWERS[name]
