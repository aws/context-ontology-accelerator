# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Joins come only from declared relationships, as on SQL: when the measure catalog declares its
relationships (the graph predicates of declared many-to-one joins), a measure whose fact hop or a dimension whose hop
is not declared refuses unreachable_dimension at composition, before any fan-out check; a catalog without the list
keeps the earlier behaviour."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import AFFINITY, MEASURES, PLACED, REGION, TARGET, interest, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}


def catalog(relationships: list[str] | None) -> dict[str, object]:
    value = copy.deepcopy(MEASURES)
    value["dimensions"] = {"region": {"predicate": REGION}, "topic": {"predicate": TARGET, "through": AFFINITY}}
    if relationships is not None:
        value["relationships"] = relationships
    return value


def answer(tmp_path: Path, relationships: list[str] | None, metric: str, group_by: str | None = None) -> object:
    request: dict[str, object] = {"segments": [interest()], "metrics": [metric]}
    if group_by:
        request["groupBy"] = [{"field": group_by}]
    result = execute_measure(*write_fixture(tmp_path, measures=catalog(relationships)), request)
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    return [(g["key"], g["value"]) for g in result["groups"]] if "groups" in result else result["value"]


UNREACHABLE = ("refused", "composition", "unreachable_dimension")


@pytest.mark.parametrize(
    ("relationships", "metric", "group_by", "expected"),
    [
        ([PLACED], "sum_amount", None, "180.00"),
        ([PLACED], "sum_amount", "region", [("East", "30.00"), ("West", "150.00")]),
        ([], "sum_amount", None, UNREACHABLE),  # the fact hop ex:placed is not a declared relationship
        ([PLACED], "sum_amount", "topic", UNREACHABLE),  # ex:affinity is not declared: no path, before fan-out
        ([PLACED, AFFINITY], "sum_amount", "topic", ("refused", "composition", "fan_out_refused")),
        (None, "sum_amount", "topic", ("refused", "composition", "fan_out_refused")),
        (None, "sum_amount", None, "180.00"),
    ],
)
def test_only_declared_relationships_are_joined(
    tmp_path: Path, relationships: list[str] | None, metric: str, group_by: str | None, expected: object
) -> None:
    assert answer(tmp_path, relationships, metric, group_by) == expected


def test_a_relationship_list_must_name_iris(tmp_path: Path) -> None:
    result = execute_measure(
        *write_fixture(tmp_path, measures=catalog(["not an iri"])), {"segments": [BUYERS], "metrics": ["sum_amount"]}
    )
    assert (result["stage"], result["code"], result.get("path")) == ("definition", "invalid_iri", "/relationships/0")
