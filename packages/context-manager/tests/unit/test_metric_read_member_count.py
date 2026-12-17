# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``metrics: [member_count]``: distinct members of the entity, ungrouped or by one dimension.

A grouped member count also carries the ungrouped total from the same statement
(``GROUP BY GROUPING SETS ((dim), ())``), and COA refuses ``incomplete_dimension`` when a
single-valued dimension's groups do not add up to it; a declared multi-valued
dimension is answered with an overlap flag instead.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_serve.tier1.measure_decode import GroupValue, MetricAnswer, decode_rows
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import (
    MEMBER_COUNT,
    BoundSegment,
    ComposeRefusal,
    MetricRead,
    RefusalReason,
)

from .test_metric_read_sql import CATALOG, JAZZ

pytestmark = pytest.mark.unit

_JAZZ = BoundSegment("interested_in", {"topic": JAZZ, "threshold": 0.5, "evidence": "observed"})
_EXISTS = (
    "EXISTS (SELECT 1 FROM suite_d_fm.interests s0 WHERE s0.customer_id = f.customer_id"
    " AND s0.topic = 'https://example.test/suite-d/id/topic/jazz' AND s0.score >= 0.5"
    " AND s0.evidence = 'observed')"
)


def _compiled(read: MetricRead, catalog=CATALOG) -> CompiledRead:
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead), compiled
    return compiled


def _count(*segments: BoundSegment, **kw) -> MetricRead:
    return MetricRead("customer", MEMBER_COUNT, segments=segments, **kw)


def _group(key: object, n: int) -> dict[str, object]:
    return {"is_total": 0, "group_key": key, "member_count": n}


def _total(n: int) -> dict[str, object]:
    return {"is_total": 1, "group_key": None, "member_count": n}


def test_ungrouped_member_count_is_distinct_entity_keys_from_the_entity_dataset() -> None:
    assert _compiled(_count(_JAZZ)).sql == (
        f"SELECT COUNT(DISTINCT f.customer_id) AS member_count\nFROM suite_d_fm.customers f\nWHERE {_EXISTS}"
    )


def test_grouped_member_count_carries_the_total_from_the_same_statement() -> None:
    compiled = _compiled(_count(_JAZZ, group_by="customers.region"))
    assert compiled.sql == (
        "SELECT GROUPING(f.region) AS is_total, f.region AS group_key, COUNT(DISTINCT f.customer_id) AS member_count\n"
        "FROM suite_d_fm.customers f\n"
        f"WHERE {_EXISTS}\n"
        "GROUP BY GROUPING SETS ((f.region), ())\n"
        "ORDER BY is_total DESC, group_key NULLS LAST\n"
        "LIMIT 1002"
    )
    assert compiled.agg is None and compiled.grouped


def test_member_count_with_zero_segments_counts_every_member() -> None:
    assert (
        _compiled(_count()).sql == "SELECT COUNT(DISTINCT f.customer_id) AS member_count\nFROM suite_d_fm.customers f"
    )


def test_multi_valued_dimension_groups_member_counts_with_overlap() -> None:
    fields = dict(CATALOG.datasets["customers"].fields)
    fields["region"] = dataclasses.replace(fields["region"], multi_valued=True)
    customers = dataclasses.replace(CATALOG.datasets["customers"], fields=fields)
    mv = dataclasses.replace(CATALOG, datasets={**CATALOG.datasets, "customers": customers})
    compiled = _compiled(_count(_JAZZ, group_by="customers.region"), mv)
    answer = decode_rows(compiled, [_total(2), _group("East", 2), _group("West", 1)])
    assert answer == MetricAnswer(groups=(GroupValue("East", 2), GroupValue("West", 1)), overlap=True)


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        # Jazz West 1 (C1), East 1 (C2), total 2.
        (
            [_total(2), _group("East", 1), _group("West", 1)],
            MetricAnswer(groups=(GroupValue("East", 1), GroupValue("West", 1))),
        ),
        # Empty segment: no groups.
        ([_total(0)], MetricAnswer(groups=())),
        ([], MetricAnswer(groups=())),
    ],
)
def test_grouped_member_count_answers(rows: list[dict[str, object]], expected: MetricAnswer) -> None:
    assert decode_rows(_compiled(_count(_JAZZ, group_by="customers.region")), rows) == expected


def test_members_without_a_dimension_value_are_a_group_of_their_own() -> None:
    rows = [_total(4), _group("north", 2), _group("south", 1), _group(None, 1)]
    answer = decode_rows(_compiled(_count(_JAZZ, group_by="customers.region")), rows)
    assert answer == MetricAnswer(groups=(GroupValue("north", 2), GroupValue("south", 1), GroupValue(None, 1)))


@pytest.mark.parametrize(
    "rows",
    [
        # north 2 + south 1 = 3 < 4 members: a member is in no group.
        [_total(4), _group("north", 2), _group("south", 1)],
        # The same data with region single-valued: West 1 + East 2 = 3 > 2 members.
        [_total(2), _group("East", 2), _group("West", 1)],
    ],
)
def test_groups_that_do_not_cover_the_cohort_are_incomplete_dimension(rows: list[dict[str, object]]) -> None:
    answer = decode_rows(_compiled(_count(_JAZZ, group_by="customers.region")), rows)
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.INCOMPLETE_DIMENSION


def test_member_count_overflow_is_refused_before_coverage() -> None:
    one = dataclasses.replace(CATALOG, max_groups=1)
    compiled = _compiled(_count(_JAZZ, group_by="customers.region"), one)
    answer = decode_rows(compiled, [_total(2), _group("East", 2), _group("West", 1)])
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.ROW_LIMIT


def test_members_without_a_value_count_against_max_groups() -> None:
    one = dataclasses.replace(CATALOG, max_groups=1)
    compiled = _compiled(_count(_JAZZ, group_by="customers.region"), one)
    answer = decode_rows(compiled, [_total(3), _group("East", 2), _group(None, 1)])
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.ROW_LIMIT


def test_ungrouped_member_count_value() -> None:
    assert decode_rows(_compiled(_count(_JAZZ)), [{"member_count": 2}]) == MetricAnswer(value=2)


def test_member_groups_without_the_total_row_are_malformed() -> None:
    answer = decode_rows(_compiled(_count(_JAZZ, group_by="customers.region")), [_group("East", 1), _group("West", 1)])
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.MALFORMED_RESULT


_RED_CHILD = "red: a child-table multi-valued dimension cannot group member counts"


def test_member_counts_group_by_a_multi_valued_child_dimension_with_overlap() -> None:
    # interests.topic is declared multi-valued and reached interests -> customers: a member is
    # counted under each of its topics, which COUNT(DISTINCT member) cannot inflate.
    compiled = _compiled(_count(BoundSegment("buyers"), group_by="interests.topic"))
    assert compiled.overlap
    assert "LEFT JOIN suite_d_fm.interests j0 ON j0.customer_id = f.customer_id" in compiled.sql
    assert "GROUP BY GROUPING SETS ((j0.topic), ())" in compiled.sql
    assert measure_shape_error(compiled.sql, CATALOG) is None


def test_the_reverse_join_is_only_admitted_for_member_counts() -> None:
    compiled = _compiled(_count(BoundSegment("buyers"), group_by="interests.topic"))
    summed = compiled.sql.replace(
        "COUNT(DISTINCT f.customer_id) AS member_count",
        "SUM(f.credit) AS sum_value, COUNT(f.credit) AS value_count, COUNT(*) AS row_count,"
        " COUNT(DISTINCT f.customer_id) AS fact_count",
    )
    assert summed != compiled.sql
    assert measure_shape_error(summed, CATALOG) is not None


def test_measures_by_a_multi_valued_child_dimension_stay_refused() -> None:
    read = MetricRead("customer", "customer_credit", segments=(BoundSegment("buyers"),), group_by="interests.topic")
    refused = compile_read(read, CATALOG)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.FAN_OUT_REFUSED
