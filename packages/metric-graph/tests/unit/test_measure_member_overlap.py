# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A dimension declared multiValued in source policy is admitted
for grouped member counts, counting a member in every group it belongs to and reporting the overlap; a member with no
value still refuses incomplete_dimension; SUM and AVG stay refused."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from measure_support import POLICY, REGION, request, write_fixture

from coa_metric_graph.admission import load_sources
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.models import AdmissionError

MULTI = {**POLICY, REGION: {"multiValued": True, "datatypes": ["http://www.w3.org/2001/XMLSchema#string"]}}


def grouped(tmp_path: Path, metric: str, variant: str) -> dict:
    metrics, sources, catalog = write_fixture(tmp_path, variant, policy=MULTI)
    return execute_measure(metrics, sources, catalog, request(metric, group_by="region"))


def test_multi_valued_member_counts_report_overlap(tmp_path: Path) -> None:
    result = grouped(tmp_path, "member_count", "MULTI_REGION")
    assert result["status"] == "ok", result
    assert [(g["key"], g["value"]) for g in result["groups"]] == [("East", 2), ("West", 1)]
    assert result["overlap"] is True


def test_multi_valued_without_overlap_reports_none(tmp_path: Path) -> None:
    result = grouped(tmp_path, "member_count", "FM")
    assert (result["status"], result["overlap"]) == ("ok", False)


def test_a_member_without_any_value_is_the_null_group(tmp_path: Path) -> None:
    result = grouped(tmp_path, "member_count", "MISSING_REGION")
    assert (result["status"], result["groups"][-1]) == ("ok", {"key": None, "value": 1}), result


@pytest.mark.parametrize("metric", ["sum_amount", "avg_amount"])
def test_sum_and_avg_over_a_multi_valued_dimension_are_refused(tmp_path: Path, metric: str) -> None:
    result = grouped(tmp_path, metric, "MULTI_REGION")
    assert (result["status"], result["stage"], result["code"]) == ("refused", "composition", "fan_out_refused")


def test_single_valued_member_counts_report_no_overlap(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    result = execute_measure(metrics, sources, catalog, request("member_count", group_by="region"))
    assert (result["status"], result["overlap"]) == ("ok", False)


def test_functional_and_multi_valued_together_are_refused(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(
        tmp_path, policy={**POLICY, REGION: {"functional": True, "multiValued": True}}
    )
    raw = json.loads(sources.read_text())
    with pytest.raises(AdmissionError) as caught:
        load_sources(sources)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("configuration", "invalid_shape")
    assert raw["sources"]["fm"]["predicate_policy"][REGION]["multiValued"] is True
