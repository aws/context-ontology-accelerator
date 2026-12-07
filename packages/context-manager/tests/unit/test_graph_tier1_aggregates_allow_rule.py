# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 answers an aggregate only when the question asks for
the value itself.

The phrasing set (fixtures/graph-aggregate-phrasings.json, 128 rows) runs through the real serve
client against the graph aggregate catalog. A row expected to decline posts nothing; a row expected to bind answers at
Tier 1 (with the named metric); an "as base" row keeps the tier it got before graph Tier 1. One row is decided
otherwise (DECIDED).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .graph_tier1_fakes import Route
from .test_graph_tier1_route import _answers, _Harness

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[4] / "tests" / "unit" / "fixtures"
CONTRACT = json.loads((FIXTURES / "t1a-catalog-and-calls.json").read_text())
ROWS = json.loads((Path(__file__).parent / "fixtures" / "graph-aggregate-phrasings.json").read_text())["rows"]
DECIDED = {
    "Average YouTube": "decline",  # it names no measure: the average of what?
    "How many households have YouTube?": "bind",  # a bare value takes its segment's default, as on SQL
}


def _expected(row: dict) -> str:
    expected = DECIDED.get(row["question"], row["expected"])
    if expected == "as base":
        return "bind" if row["base_tier"] == 1 else "decline"
    return expected


@pytest.fixture(scope="module")
def harness() -> _Harness:
    return _Harness(Route(catalog=CONTRACT["catalog"], answers=_answers()))


@pytest.mark.parametrize("row", ROWS, ids=[f"{r['set']}: {r['question']}" for r in ROWS])
async def test_each_phrasing_binds_or_declines_as_expected(row: dict, harness: _Harness) -> None:
    h = harness
    h.route.requests.clear()
    h.endpoint.queries.clear()
    outcome = await h.resolve(row["question"])
    posted = h.route.posted()
    expected = _expected(row)
    if expected == "decline":
        assert posted == [] and outcome.response is None, posted
        return
    assert outcome.response is not None and outcome.response.result.tier == 1, h.step().detail
    if expected.startswith("bind:"):
        assert [call["metrics"] for call in posted] == [[expected.removeprefix("bind:")]]
