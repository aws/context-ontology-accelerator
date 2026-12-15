# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Ungrouped member counts and members reads over 1-8 segments in one flat AND/OR group.

1-2 AND-ed segments keep the legacy members/count compiler (byte-identical); more, or OR, use the cohort shape: the
same inline rendering under AND, and { segment } UNION { segment } under OR, each guarded as exactly that shape.
Fixture: jazz interest = C1, C2; soccer interest = C1; interested_in(jazz, 0.75) = C1, C2; buyers = C1, C2, C3.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from cohort_support import compiled_cohort
from measure_support import CUSTOMER, ID, JAZZ, interest, write_fixture

from coa_metric_graph.admission import load_catalog
from coa_metric_graph.cohort_guard import guard_union
from coa_metric_graph.measure_catalog import load_measure_catalog, resolve_request
from coa_metric_graph.measure_members import compile_members
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.models import AdmissionError

BUYERS = {"segment": "buyers"}
SOCCER_FANS = interest(ID + "soccer")
JAZZ_075 = {"segment": "interested_in", "params": {"topic": JAZZ, "threshold": 0.75}}
C1, C2, C3 = (ID + name for name in ("C1", "C2", "C3"))


def members(tmp_path: Path, segments: list[dict[str, object]], logic: str = "AND", bound: int = 10) -> object:
    request = {"segments": segments, "segmentLogic": logic, "read": "members", "maxMembers": bound}
    result = execute_measure(*write_fixture(tmp_path), request)
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    return [item["value"] for item in result["members"]]  # type: ignore[union-attr]


def count(tmp_path: Path, segments: list[dict[str, object]], logic: str = "AND") -> object:
    request = {"segments": segments, "segmentLogic": logic, "metrics": ["member_count"]}
    result = execute_measure(*write_fixture(tmp_path), request)
    return result["value"] if result["status"] == "ok" else (result["status"], result["stage"], result["code"])


CASES = [
    ([interest(), SOCCER_FANS, BUYERS], "AND", [C1]),
    ([SOCCER_FANS, JAZZ_075], "OR", [C1, C2]),
    ([SOCCER_FANS, BUYERS], "OR", [C1, C2, C3]),
    ([SOCCER_FANS, interest(), JAZZ_075], "OR", [C1, C2]),
    ([interest()] * 8, "AND", [C1, C2]),
    ([SOCCER_FANS] * 7 + [BUYERS], "OR", [C1, C2, C3]),
]


@pytest.mark.parametrize(("segments", "logic", "expected"), CASES)
def test_members_reads_over_a_flat_group(
    tmp_path: Path, segments: list[dict[str, object]], logic: str, expected: list[str]
) -> None:
    assert members(tmp_path, segments, logic) == expected


@pytest.mark.parametrize(("segments", "logic", "expected"), CASES)
def test_member_counts_over_a_flat_group(
    tmp_path: Path, segments: list[dict[str, object]], logic: str, expected: list[str]
) -> None:
    assert count(tmp_path, segments, logic) == len(expected)


def test_nine_segments_refuse_on_both_reads(tmp_path: Path) -> None:
    refused = ("refused", "request_shape", "unsupported_composition")
    assert members(tmp_path, [BUYERS] * 9) == refused
    (tmp_path / "count").mkdir()
    assert count(tmp_path / "count", [BUYERS] * 9) == refused


def test_an_or_read_past_its_bound_is_refused_row_limit(tmp_path: Path) -> None:
    everyone = members(tmp_path, [SOCCER_FANS, JAZZ_075], "OR", bound=10)
    assert isinstance(everyone, list) and len(everyone) > 1
    refused = members(tmp_path, [SOCCER_FANS, JAZZ_075], "OR", bound=1)
    assert isinstance(refused, tuple) and (refused[0], refused[2]) == ("refused", "row_limit")


def test_one_or_two_and_segments_keep_the_legacy_text(tmp_path: Path) -> None:
    """Without a measure catalog, 1-2 AND segments keep the legacy text; with one, the read is on the class."""
    paths = write_fixture(tmp_path)
    for segments in ([interest()], [interest(), BUYERS]):
        plain = {"segments": segments, "read": "members", "maxMembers": 10}
        legacy, _ = compile_members(paths[0], paths[1], plain)
        explicit, _ = compile_members(paths[0], paths[1], {**plain, "segmentLogic": "AND"})
        assert explicit.query == legacy.query and "UNION" not in legacy.query
        anchored, _ = compile_members(paths[0], paths[1], plain, measures_path=paths[2])
        assert CUSTOMER in anchored.query and CUSTOMER not in legacy.query


def test_the_cohort_guard_admits_exactly_the_rendered_shape(tmp_path: Path) -> None:
    """The structural guard admits the compiled OR text and refuses its mutations."""
    paths = write_fixture(tmp_path)
    request = {"segments": [SOCCER_FANS, JAZZ_075], "segmentLogic": "OR", "metrics": ["member_count"]}
    compiled = compiled_cohort(paths, request)  # the OR union runs on the cohort route
    conditions = resolve_request(load_catalog(paths[0]), load_measure_catalog(paths[2]), request).conditions
    assert "UNION" in compiled.query  # type: ignore[union-attr]
    guard_union(compiled.query, conditions, compiled.source, "count")  # type: ignore[union-attr]
    for tampered in (compiled.query.replace("UNION", ""), compiled.query.replace("COUNT(DISTINCT", "COUNT(")):  # type: ignore[union-attr]
        with pytest.raises(AdmissionError):
            guard_union(tampered, conditions, compiled.source, "count")  # type: ignore[union-attr]
