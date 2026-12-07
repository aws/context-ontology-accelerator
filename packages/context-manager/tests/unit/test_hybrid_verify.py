# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The hybrid verify engine: fail-closed per-report checks, caps, deadline, and code-side aggregation."""

from __future__ import annotations

import asyncio

import pytest
from coa_serve.deadline import Deadline
from coa_serve.tier3.hybrid import (
    Candidate,
    ProbeResult,
    VerifyOutcome,
    count_groups_over,
    distinct_values,
    groups_over,
    verify_candidates,
)

pytestmark = pytest.mark.unit


class _MapProbe:
    """A probe whose verdict and extracted fields come from a per-record map."""

    def __init__(self, verdicts: dict[str, ProbeResult]) -> None:
        self._verdicts = verdicts

    async def check(self, candidate: Candidate) -> ProbeResult:
        return self._verdicts[candidate.record_id]


def _cands(*ids: str) -> list[Candidate]:
    return [Candidate(record_id=i) for i in ids]


async def test_counts_only_confirmed_candidates():
    cands = _cands("a", "b", "c")
    probe = _MapProbe(
        {
            "a": ProbeResult("a", True),
            "b": ProbeResult("b", False),
            "c": ProbeResult("c", True),
        }
    )
    out = await verify_candidates(cands, probe)
    assert out.match_count == 2
    assert out.total == 3
    assert out.complete
    assert {r.record_id for r in out.matched} == {"a", "c"}


async def test_probe_that_raises_leaves_candidate_unchecked_never_counted():
    class _Raises:
        async def check(self, candidate: Candidate) -> ProbeResult:
            if candidate.record_id == "b":
                raise RuntimeError("boom")
            return ProbeResult(candidate.record_id, True)

    out = await verify_candidates(_cands("a", "b", "c"), _Raises())
    assert out.match_count == 2  # b is unchecked, not a match
    assert [r.record_id for r in out.unchecked] == ["b"]
    assert not out.complete  # unchecked present


async def test_probe_matched_none_is_unchecked():
    probe = _MapProbe({"a": ProbeResult("a", None), "b": ProbeResult("b", True)})
    out = await verify_candidates(_cands("a", "b"), probe)
    assert out.match_count == 1
    assert len(out.unchecked) == 1


async def test_cap_limits_verified_candidates():
    probe = _MapProbe({i: ProbeResult(i, True) for i in ("a", "b", "c")})
    out = await verify_candidates(_cands("a", "b", "c"), probe, max_candidates=2)
    assert out.capped
    assert len(out.results) == 2
    assert out.total == 3
    assert not out.complete


async def test_concurrency_limit_is_respected():
    state = {"now": 0, "peak": 0}

    class _Tracking:
        async def check(self, candidate: Candidate) -> ProbeResult:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            await asyncio.sleep(0.01)
            state["now"] -= 1
            return ProbeResult(candidate.record_id, True)

    cands = _cands(*[str(i) for i in range(20)])
    out = await verify_candidates(cands, _Tracking(), concurrency=4)
    assert out.match_count == 20
    assert state["peak"] <= 4


async def test_deadline_abandons_slow_probes_and_marks_them_unchecked():
    class _Slow:
        async def check(self, candidate: Candidate) -> ProbeResult:
            await asyncio.sleep(5)
            return ProbeResult(candidate.record_id, True)

    deadline = Deadline(budget_s=0.1)
    out = await verify_candidates(_cands("a", "b", "c"), _Slow(), deadline=deadline)
    assert out.deadline_hit
    assert out.match_count == 0
    assert len(out.unchecked) == 3


async def test_distinct_values_dedupes_case_insensitively_and_excludes_unchecked():
    cands = [
        Candidate("1", {"make": "CESSNA"}),
        Candidate("2", {"make": "Cessna"}),
        Candidate("3", {"make": "PIPER"}),
        Candidate("4", {"make": "BEECH"}),
    ]
    probe = _MapProbe(
        {
            "1": ProbeResult("1", True),
            "2": ProbeResult("2", True),
            "3": ProbeResult("3", True),
            "4": ProbeResult("4", None),  # unchecked: BEECH must not appear
        }
    )
    out = await verify_candidates(cands, probe)
    fields = {c.record_id: dict(c.fields) for c in cands}
    values = distinct_values(out, "make", candidate_fields=fields)
    assert values == ["CESSNA", "PIPER"]  # one Cessna, no BEECH


async def test_distinct_values_prefers_probe_extracted_attribute():
    # Fix 6: a named attribute (operator) read from the full report, not a SQL column.
    cands = _cands("1", "2")
    probe = _MapProbe(
        {
            "1": ProbeResult("1", True, fields={"operator": "Acme Air"}),
            "2": ProbeResult("2", True, fields={"operator": "Acme Air"}),
        }
    )
    out = await verify_candidates(cands, probe)
    assert distinct_values(out, "operator") == ["Acme Air"]


async def test_groups_over_threshold_is_strictly_greater_and_ignores_unchecked():
    # Four states; CA has 4 matched, LA has 2, plus an unchecked CA that must not count.
    cands = [
        *[Candidate(f"ca{i}", {"state": "CA"}) for i in range(4)],
        Candidate("ca_un", {"state": "CA"}),
        *[Candidate(f"la{i}", {"state": "LA"}) for i in range(2)],
    ]
    verdicts = {c.record_id: ProbeResult(c.record_id, True) for c in cands}
    verdicts["ca_un"] = ProbeResult("ca_un", None)
    out = await verify_candidates(cands, _MapProbe(verdicts))
    fields = {c.record_id: dict(c.fields) for c in cands}
    groups = groups_over(out, "state", 3, candidate_fields=fields)
    assert groups == [("CA", 4)]  # LA (2) below threshold, unchecked CA excluded
    assert count_groups_over(out, "state", 3, candidate_fields=fields) == 1


async def test_empty_candidate_set():
    out = await verify_candidates([], _MapProbe({}))
    assert out == VerifyOutcome(results=(), total=0, capped=False)
    assert out.match_count == 0
