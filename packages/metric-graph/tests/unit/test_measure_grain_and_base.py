# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Measures the profile must refuse, as on SQL: a member-grain measure is not served in release one (
unsupported_feature at request_shape), and a measured value on the member side summed over facts fans out (
fan_out_refused at composition, after binding)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import MEASURES, REGION, interest, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}


def catalog() -> dict[str, object]:
    value = copy.deepcopy(MEASURES)
    measures = value["measures"]
    assert isinstance(measures, dict)
    measures["avg_per_member"] = {**measures["avg_amount"], "grain": "MEMBER"}
    measures["avg_per_fact"] = {**measures["avg_amount"], "grain": "FACT"}
    measures["region_via_orders"] = {**measures["sum_amount"], "value": REGION, "fieldOn": "member"}
    return value


def answer(tmp_path: Path, metric: str, *segments: dict[str, object]) -> tuple[object, ...]:
    request = {"segments": list(segments) or [BUYERS], "metrics": [metric]}
    result = execute_measure(*write_fixture(tmp_path, measures=catalog()), request)
    return (result["status"], result.get("stage"), result.get("code"))


@pytest.mark.parametrize(
    ("metric", "segments", "expected"),
    [
        ("avg_per_member", (interest(),), ("refused", "request_shape", "unsupported_feature")),
        ("avg_per_fact", (), ("ok", None, None)),
        ("region_via_orders", (), ("refused", "composition", "fan_out_refused")),
        ("region_via_orders", ({"segment": "interested_in"},), ("refused", "binding", "unbound_parameter")),
    ],
)
def test_measures_outside_the_profile_refuse_with_the_sql_codes(
    tmp_path: Path, metric: str, segments: tuple[dict[str, object], ...], expected: tuple[object, ...]
) -> None:
    assert answer(tmp_path, metric, *segments) == expected


def test_an_unknown_grain_is_refused_at_load(tmp_path: Path) -> None:
    value = catalog()
    value["measures"]["avg_per_member"]["grain"] = "SESSION"  # type: ignore[index]
    request = {"segments": [BUYERS], "metrics": ["avg_amount"]}
    result = execute_measure(*write_fixture(tmp_path, measures=value), request)
    assert (result["stage"], result["code"], result.get("path")) == (
        "definition",
        "bad_definition",
        "/measures/avg_per_member/grain",
    )
