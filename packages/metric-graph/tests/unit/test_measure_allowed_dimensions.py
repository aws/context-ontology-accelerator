# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A metric's allowedDimensions narrows its declared dimensions, never widens them, as on SQL: grouping
outside the list refuses undeclared_dimension, and a list naming an undeclared dimension is refused at load."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import MEASURES, REGION, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}


def catalog(allowed: list[str]) -> dict[str, object]:
    value = copy.deepcopy(MEASURES)
    measures = value["measures"]
    assert isinstance(measures, dict)
    measures["sum_regiononly"] = {**measures["sum_amount"], "allowedDimensions": allowed}
    value["dimensions"] = {"region": {"predicate": REGION}, "region_again": {"predicate": REGION}}
    return value


def grouped(tmp_path: Path, allowed: list[str], field: str) -> dict:
    request = {"segments": [BUYERS], "metrics": ["sum_regiononly"], "groupBy": [{"field": field}]}
    return execute_measure(*write_fixture(tmp_path, measures=catalog(allowed)), request)


def test_a_dimension_inside_the_list_is_served(tmp_path: Path) -> None:
    result = grouped(tmp_path, ["region"], "region")
    assert [(g["key"], g["value"]) for g in result["groups"]] == [("East", "30.00"), ("West", "170.00")]


def test_a_declared_dimension_outside_the_list_refuses(tmp_path: Path) -> None:
    result = grouped(tmp_path, ["region"], "region_again")
    assert (result["status"], result["stage"], result["code"]) == ("refused", "query_semantics", "undeclared_dimension")


def test_ungrouped_reads_are_unaffected(tmp_path: Path) -> None:
    request = {"segments": [BUYERS], "metrics": ["sum_regiononly"]}
    assert execute_measure(*write_fixture(tmp_path, measures=catalog(["region"])), request)["value"] == "200.00"


@pytest.mark.parametrize("allowed", [["nosuch"], "region"])
def test_a_list_that_widens_or_is_malformed_is_refused_at_load(tmp_path: Path, allowed: object) -> None:
    result = grouped(tmp_path, allowed, "region")  # type: ignore[arg-type]
    assert (result["status"], result["stage"], result.get("path"), result.get("rule")) == (
        "refused",
        "definition",
        "/measures/sum_regiononly/allowedDimensions",
        "measure.allowed-dimensions",
    )
