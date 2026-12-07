# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tier 1 (the shared filter_contract): multi-value filters in Cube's idiom, read by the shared
coa_common.filter_options, on measure reads, member counts and members reads.

A filter is {dimension, operator, values}: equals with several values is ANY of them (SPARQL IN), notEquals NONE of
them (NOT IN), gt, gte, lt and lte exactly one value; 1 to 50 values, each typed by the field. The value order never
changes the query. The refusal codes are the shared reading's: invalid_shape (empty or non-list values, a
comparison with several values, both forms in one filter), unsupported_composition (51 values), not_in_enum (an
operator outside the enum), invalid_type (a boolean, or a value of the wrong type for the field). The graph seam form
{field, op: EQ..LTE, value} and the legacy wire form {field, op: eq..lte, value} stay one value. A zero-segment read
whose filters are all on facts refuses unsupported_composition (no member space). Fixture: buyers = C1, C2, C3;
regions C1 West, C2 East, C3 West; amounts O1 100.00 and O2 50.00 (C1), O3 30.00 (C2), O4 20.00 (C3).
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from tier1_support import typed_paths

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

BUYERS = {"segment": "buyers"}
COUNT = {"metrics": ["member_count"]}
MEMBERS = {"read": "members", "maxMembers": 10}
SUM = {"metrics": ["sum_amount"]}


def cube(dimension: str, operator: str, *values: object) -> dict[str, object]:
    return {"dimension": dimension, "operator": operator, "values": list(values)}


def paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    return typed_paths(tmp_path)  # memberClass ex:Customer; C1, C2, C3 typed


def answer(tmp_path: Path, read: dict[str, object], *filters: object, segments: object = None) -> object:
    request = {"segments": [BUYERS] if segments is None else segments, **read, "filters": list(filters)}
    result = execute_measure(*paths(tmp_path), request)
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    if "members" in result:
        return [item["value"].rsplit("/", 1)[1] for item in result["members"]]  # type: ignore[union-attr]
    return result["value"]


@pytest.mark.parametrize(
    ("read", "filters", "expected"),
    [
        (COUNT, [cube("region", "equals", "West", "East")], 3),
        (COUNT, [cube("region", "equals", "West")], 2),
        (COUNT, [cube("region", "notEquals", "West", "East")], 0),
        (COUNT, [cube("region", "notEquals", "East")], 2),
        (MEMBERS, [cube("region", "equals", "East", "North")], ["C2"]),
        (MEMBERS, [cube("region", "notEquals", "North", "East")], ["C1", "C3"]),
        (SUM, [cube("region", "equals", "East", "West")], "200.00"),
        (SUM, [cube("amount", "equals", 100, Decimal("50.0"))], "150.00"),  # by value
        (SUM, [cube("amount", "notEquals", 100, 50)], "50.00"),  # O3 30 + O4 20
        (SUM, [cube("amount", "gte", 50)], "150.00"),
        (SUM, [cube("amount", "lt", 30)], "20.00"),
        (SUM, [cube("region", "equals", "West"), cube("amount", "gt", 60)], "100.00"),  # O1
        (SUM, [{"field": "region", "op": "eq", "value": "East"}], "30.00"),  # the legacy wire form
        (SUM, [{"field": "region", "op": "EQ", "value": "East"}], "30.00"),  # the graph seam form
    ],
)
def test_multi_value_filters(tmp_path: Path, read: dict[str, object], filters: list[object], expected: object) -> None:
    assert answer(tmp_path, read, *filters) == expected


@pytest.mark.parametrize(
    ("read", "filters", "expected"),
    [
        (COUNT, [cube("region", "equals", "West", "East")], 3),
        (MEMBERS, [cube("region", "notEquals", "West")], ["C2"]),
    ],
)
def test_multi_value_filter_only_cohorts(
    tmp_path: Path, read: dict[str, object], filters: list[object], expected: object
) -> None:
    assert answer(tmp_path, read, *filters, segments=[]) == expected


@pytest.mark.parametrize(
    ("bad", "code"),
    [
        (cube("region", "equals"), ("request_shape", "invalid_shape")),
        ({"dimension": "region", "operator": "equals", "values": "West"}, ("request_shape", "invalid_shape")),
        (cube("amount", "gt", 1, 2), ("request_shape", "invalid_shape")),
        ({**cube("region", "equals", "West"), "field": "region"}, ("request_shape", "invalid_shape")),
        (cube("region", "equals", *[f"r{n}" for n in range(51)]), ("request_shape", "unsupported_composition")),
        (cube("region", "EQUALS", "West"), ("request_shape", "not_in_enum")),
        (cube("region", "eq", "West"), ("request_shape", "not_in_enum")),
        (cube("region", "equals", True), ("query_semantics", "invalid_type")),  # check-order step 4
        (cube("region", "equals", "West", 5), ("query_semantics", "invalid_type")),
        (cube("amount", "equals", 100, "50"), ("query_semantics", "invalid_type")),
    ],
)
def test_the_shared_refusals(tmp_path: Path, bad: dict[str, object], code: tuple[str, str]) -> None:
    for read in (SUM, COUNT, MEMBERS):
        assert answer(tmp_path, read, bad) == ("refused", *code), read


def test_fifty_values_are_served(tmp_path: Path) -> None:
    assert answer(tmp_path, COUNT, cube("region", "equals", "West", *[f"r{n}" for n in range(49)])) == 2


def test_only_fact_filters_with_zero_segments_have_no_member_space(tmp_path: Path) -> None:
    for read in (COUNT, MEMBERS):
        result = answer(tmp_path, read, cube("amount", "gt", 40), segments=[])
        assert result == ("refused", "request_shape", "unsupported_composition"), read


def test_the_value_order_never_changes_the_query(tmp_path: Path) -> None:
    files = paths(tmp_path)
    queries = {
        compile_measure(*files, {"segments": [BUYERS], **read, "filters": [cube("region", "equals", *values)]}).query  # type: ignore[union-attr]
        for values in (("West", "East"), ("East", "West"), ("East", "West", "East"))
        for read in (SUM,)
    }
    assert len(queries) == 1


STRING = "<http://www.w3.org/2001/XMLSchema#string>"
TAMPERS = {  # the list compares by value: (?q0 = "East" || ?q0 = "West")
    "dropped_value": lambda q: q.replace(f' || ?q0 = "West"^^{STRING}', ""),
    "or_to_and": lambda q: q.replace(" || ?q0 = ", " && ?q0 = ", 1),
    "other_value": lambda q: q.replace('"East"^^', '"North"^^', 1),
}


@pytest.mark.parametrize("read", [SUM, COUNT])
@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_the_guard_binds_the_value_list(tmp_path: Path, name: str, read: dict[str, object]) -> None:
    request = {"segments": [BUYERS], **read, "filters": [cube("region", "equals", "West", "East")]}
    compiled = compile_measure(*paths(tmp_path), request)
    tampered = TAMPERS[name](compiled.query)  # type: ignore[union-attr]
    assert tampered != compiled.query, name  # type: ignore[union-attr]
    with pytest.raises(AdmissionError):
        guard_measure_query(tampered, compiled.spec, compiled.source)  # type: ignore[union-attr]
