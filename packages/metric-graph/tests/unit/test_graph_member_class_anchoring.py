# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Graph reads are anchored on the member class, check filters in one order, and read notEquals as none-of.

Fail closed: a filter-only read on a catalog without memberClass refuses (here a Product P9 with region West
would otherwise count). With memberClass declared, every count and members read, segment-only or grouped, is
anchored on ?member rdf:type <memberClass>, so a Product P8 with a jazz edge never counts, and a filter every member
satisfies never shrinks the cohort. The current shared reading: an operator outside the enum with empty values
is invalid_shape (shape first). The check order runs as steps across all filters: every shape, then every
field, every operator, every value type, then every allowed value. Zero segments and an undeclared dimension is
undeclared_filter. notEquals means none of the member's values equals any listed value: C11 (regions West
and East) never passes notEquals West, on every read.
Fixture (tier1_support): customers C1 West, C2 East, C3 West typed ex:Customer; buyers C1, C2, C3; jazz C1, C2.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import SCHEMA
from tier1_support import CUSTOMER, typed_paths

from coa_metric_graph.measure_runtime import execute_measure

PRODUCT = SCHEMA + "Product"
P9 = f'id:P9 a <{PRODUCT}> ; ex:region "West" .'
P8 = f'id:P8 a <{PRODUCT}> ; ex:region "West" ; ex:affinity id:i8 . id:i8 ex:target id:jazz .'
C11 = f'id:C11 a <{CUSTOMER}> ; ex:region "West" , "East" ; ex:placed id:O11 . id:O11 ex:amount "7.00"^^xsd:decimal .'
COUNT = {"metrics": ["member_count"]}
MEMBERS = {"read": "members", "maxMembers": 10}
SUM = {"metrics": ["sum_amount"]}
JAZZ = {"segment": "interest", "params": {"topic": "https://example.test/fm/id/jazz"}}


def cube(dimension: str, operator: object, *values: object) -> dict[str, object]:
    return {"dimension": dimension, "operator": operator, "values": list(values)}


def answer(files: tuple[Path, Path, Path], read: dict[str, object], *filters: object, segments: object = ()) -> object:
    result = execute_measure(*files, {"segments": list(segments), **read, "filters": list(filters)})  # type: ignore[call-overload]
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    if "members" in result:
        return [item["value"].rsplit("/", 1)[1] for item in result["members"]]  # type: ignore[union-attr]
    return result.get("value", result.get("groups"))


@pytest.mark.parametrize("read", [COUNT, MEMBERS])
def test_a_filter_only_read_without_member_class_fails_closed(tmp_path: Path, read: dict[str, object]) -> None:
    files = typed_paths(tmp_path, member_class=False, extra=P9)
    assert answer(files, read, cube("region", "equals", "West")) == ("refused", "composition", "missing_declaration")


def test_with_the_member_class_the_product_never_counts(tmp_path: Path) -> None:
    files = typed_paths(tmp_path, extra=P9)
    assert answer(files, COUNT, cube("region", "equals", "West")) == 2  # C1, C3; not P9


@pytest.mark.parametrize(
    ("read", "filters", "expected"),
    [
        (COUNT, [], 2),  # C1, C2; not the Product P8
        (MEMBERS, [], ["C1", "C2"]),
        (COUNT, [cube("region", "notEquals", "Mars")], 2),  # a filter every member satisfies keeps the cohort
        (MEMBERS, [cube("region", "equals", "West", "East")], ["C1", "C2"]),
    ],
)
def test_every_count_and_members_read_is_anchored_on_the_member_class(
    tmp_path: Path, read: dict[str, object], filters: list[object], expected: object
) -> None:
    assert answer(typed_paths(tmp_path, extra=P8), read, *filters, segments=[JAZZ]) == expected


def test_a_grouped_member_count_is_anchored_too(tmp_path: Path) -> None:
    request = {"segments": [JAZZ], **COUNT, "groupBy": [{"field": "region"}]}
    result = execute_measure(*typed_paths(tmp_path, extra=P8), request)
    assert result["groups"] == [{"key": "East", "value": 1}, {"key": "West", "value": 1}]  # P8 (West) excluded


def test_without_a_member_class_segment_reads_refuse(tmp_path: Path) -> None:
    got = answer(typed_paths(tmp_path, member_class=False, extra=P8), COUNT, segments=[JAZZ])
    assert got == ("refused", "composition", "missing_declaration")  # was 3, the legacy members count


@pytest.mark.parametrize("read", [COUNT, MEMBERS])
def test_shape_before_operator(tmp_path: Path, read: dict[str, object]) -> None:
    got = answer(typed_paths(tmp_path), read, cube("region", "eq"), segments=[{"segment": "buyers"}])
    assert got == ("refused", "request_shape", "invalid_shape")


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([cube("region", "equals", "Mars"), cube("amount", "equals", "2")], ("query_semantics", "invalid_type")),
        ([cube("amount", "equals", "2"), cube("region", "equals", "Mars")], ("query_semantics", "invalid_type")),
        ([cube("region", "equals", "Mars"), cube("nosuch", "equals", 1)], ("query_semantics", "undeclared_filter")),
        ([cube("region", "equals", 5), cube("region", "EQUALS", "West")], ("request_shape", "not_in_enum")),
        ([cube("nosuch", "EQUALS", "x"), cube("region", "equals")], ("request_shape", "invalid_shape")),
    ],
)
@pytest.mark.parametrize("read", [SUM, COUNT])
def test_the_order_runs_as_steps_across_all_filters(
    tmp_path: Path, read: dict[str, object], filters: list[object], expected: tuple[str, str]
) -> None:
    files = typed_paths(tmp_path, allowed_region=True)
    assert answer(files, read, *filters, segments=[{"segment": "buyers"}]) == ("refused", *expected)


@pytest.mark.parametrize("read", [COUNT, MEMBERS])
def test_zero_segments_and_an_undeclared_dimension(tmp_path: Path, read: dict[str, object]) -> None:
    assert answer(typed_paths(tmp_path), read, cube("planet", "equals", "Mars")) == (
        "refused",
        "query_semantics",
        "undeclared_filter",
    )


@pytest.mark.parametrize(
    ("read", "filters", "expected"),
    [
        (COUNT, [cube("region", "notEquals", "West")], 1),  # C2; C11 has West
        (COUNT, [cube("region", "notEquals", "West", "East")], 0),
        (COUNT, [cube("region", "equals", "East")], 2),  # C2, C11
        (MEMBERS, [cube("region", "notEquals", "West")], ["C2"]),
        (MEMBERS, [cube("region", "notEquals", "North", "West")], ["C2"]),
        (SUM, [cube("region", "notEquals", "West")], "30.00"),  # O3 only; never C11's O11
        # C11's two values break the field's functional declaration: a sum refuses, as measure reads always have
        (SUM, [cube("region", "notEquals", "Mars")], ("refused", "execution", "fan_out_detected")),
    ],
)
def test_not_equals_is_none_of_the_values(
    tmp_path: Path, read: dict[str, object], filters: list[object], expected: object
) -> None:
    assert answer(typed_paths(tmp_path, extra=C11), read, *filters, segments=[{"segment": "buyers"}]) == expected
