# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Grouped member counts with the member-coverage check in the UNION form (default)."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import BLUES, OPERA, interest, request, write_fixture

from coa_metric_graph.measure_runtime import compile_measure, execute_measure


def counts(tmp_path: Path, variant: str = "FM", *segments: dict[str, object], **fixture: object) -> tuple[object, ...]:
    metrics, sources, catalog = write_fixture(tmp_path, variant, **fixture)  # type: ignore[arg-type]
    result = execute_measure(metrics, sources, catalog, request("member_count", *segments, group_by="region"))
    if result["status"] == "refused":
        return ("refused", result["stage"], result["code"])
    return ("ok", [(group["key"], group["value"]) for group in result["groups"]])


def test_jazz_member_count_by_region(tmp_path: Path) -> None:
    assert counts(tmp_path) == ("ok", [("East", 1), ("West", 1)])


def test_groups_that_count_a_member_twice_refuse_incomplete_dimension(tmp_path: Path) -> None:
    assert counts(tmp_path, "MULTI_REGION", interest()) == ("refused", "execution", "incomplete_dimension")


@pytest.mark.parametrize(
    ("variant", "segment", "groups"),
    [
        ("MISSING_REGION", interest(), [("East", 1), ("West", 1), (None, 1)]),
        ("ALL_MISSING", interest(BLUES), [(None, 1)]),
    ],
)
def test_members_without_a_value_are_the_null_group(
    tmp_path: Path, variant: str, segment: dict[str, object], groups: list[tuple[object, int]]
) -> None:
    assert counts(tmp_path, variant, segment) == ("ok", groups)


def test_an_empty_cohort_has_no_groups(tmp_path: Path) -> None:
    assert counts(tmp_path, "FM", interest(OPERA)) == ("ok", [])


def test_overflow_refuses_row_limit(tmp_path: Path) -> None:
    assert counts(tmp_path, "FM", max_groups=1) == ("refused", "execution", "row_limit")


def test_a_non_iri_member_refuses_invalid_member(tmp_path: Path) -> None:
    assert counts(tmp_path, "BNODE_MEMBER") == ("refused", "execution", "invalid_member")


def test_member_counts_keep_the_shared_member_pattern_without_exists(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    query = compile_measure(metrics, sources, catalog, request("member_count", group_by="region")).query
    assert "EXISTS" not in query and query.count("UNION") == 1
    assert query.index("?allMembers") < query.index("UNION") < query.index("GROUP BY ?d")
    assert "(COUNT(DISTINCT ?member) AS ?count)" in query


def test_member_count_needs_a_segment(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    no_segments = {"segments": [], "metrics": ["member_count"], "groupBy": [{"field": "region"}]}
    result = execute_measure(metrics, sources, catalog, no_segments)
    assert (result["status"], result["code"]) == ("refused", "unsupported_composition")


@pytest.mark.parametrize(("max_groups", "expected"), [(2, "refused"), (3, "ok")])
def test_members_without_a_value_count_against_max_groups_as_on_sql(
    tmp_path: Path, max_groups: int, expected: str
) -> None:
    assert counts(tmp_path, "MISSING_REGION", interest(), max_groups=max_groups)[0] == expected
