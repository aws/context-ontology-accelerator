# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix B: the hybrid engine runs the candidate query, verifies reports, aggregates, and cites.

The engine is tested over fakes for its two seams (the candidate source and the
report probe), so it needs no Bedrock, OpenSearch or orchestrator.
"""

from __future__ import annotations

import pytest
from coa_serve.tier3.hybrid import (
    AggregationKind,
    Candidate,
    HybridEngine,
    HybridQuery,
    ProbeResult,
)

pytestmark = pytest.mark.unit


class _Source:
    def __init__(self, query: HybridQuery | None) -> None:
        self._query = query

    async def candidates(self, query: str, *, deadline=None) -> HybridQuery | None:
        return self._query


class _MapProbe:
    def __init__(self, verdicts: dict[str, ProbeResult]) -> None:
        self._verdicts = verdicts

    async def check(self, candidate: Candidate) -> ProbeResult:
        return self._verdicts[candidate.record_id]


async def test_falls_back_when_source_returns_none():
    engine = HybridEngine(_Source(None), _MapProbe({}))
    assert await engine.run("q") is None


async def test_falls_back_when_candidate_set_is_empty():
    engine = HybridEngine(_Source(HybridQuery((), AggregationKind.COUNT)), _MapProbe({}))
    assert await engine.run("q") is None


async def test_count_only_confirmed_candidates():
    cands = (Candidate("a"), Candidate("b"), Candidate("c"))
    probe = _MapProbe({"a": ProbeResult("a", True), "b": ProbeResult("b", False), "c": ProbeResult("c", True)})
    engine = HybridEngine(_Source(HybridQuery(cands, AggregationKind.COUNT)), probe)
    answer = await engine.run("q")
    assert answer is not None
    assert answer.answer == "2"
    assert answer.match_count == 2
    assert set(answer.citations) == {"a", "c"}
    assert not answer.lower_bound


async def test_distinct_list_reads_the_answer_column():
    cands = (Candidate("1", {"state": "CA"}), Candidate("2", {"state": "TX"}), Candidate("3", {"state": "CA"}))
    probe = _MapProbe({c.record_id: ProbeResult(c.record_id, True) for c in cands})
    engine = HybridEngine(_Source(HybridQuery(cands, AggregationKind.DISTINCT_LIST, field="state")), probe)
    answer = await engine.run("q")
    assert answer is not None
    assert answer.answer == "2 found: CA, TX"


async def test_count_groups_over_threshold():
    cands = tuple(Candidate(f"ca{i}", {"state": "CA"}) for i in range(4)) + (Candidate("tx", {"state": "TX"}),)
    probe = _MapProbe({c.record_id: ProbeResult(c.record_id, True) for c in cands})
    query = HybridQuery(cands, AggregationKind.COUNT_GROUPS_OVER, field="state", threshold=3)
    engine = HybridEngine(_Source(query), probe)
    answer = await engine.run("q")
    assert answer is not None
    assert answer.answer == "1"


async def test_unchecked_candidate_marks_a_lower_bound():
    cands = (Candidate("a"), Candidate("b"))
    probe = _MapProbe({"a": ProbeResult("a", True), "b": ProbeResult("b", None)})
    engine = HybridEngine(_Source(HybridQuery(cands, AggregationKind.COUNT)), probe)
    answer = await engine.run("q")
    assert answer is not None
    assert answer.lower_bound
    assert answer.answer.startswith("1 (at least")
