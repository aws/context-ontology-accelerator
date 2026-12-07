# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Measure request shape and references, in the order the stages check them."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import CUSTOMER, JAZZ, interest, request, write_fixture

from coa_metric_graph.compiler import compile_request
from coa_metric_graph.measure_runtime import execute_measure


def refused(tmp_path: Path, value: dict) -> tuple[str, str]:
    metrics, sources, catalog = write_fixture(tmp_path)
    result = execute_measure(metrics, sources, catalog, value)
    assert result["status"] == "refused", result
    return result["stage"], result["code"]


@pytest.mark.parametrize(
    "value",
    [
        {"segments": [{**interest(), "polarity": "exclude"}], "metrics": ["sum_amount"]},
        {**request("sum_amount"), "orderBy": [{"metric": "sum_amount"}]},
        {**request("sum_amount"), "limit": 5},
    ],
)
def test_reserved_members_refuse_unsupported_feature(tmp_path: Path, value: dict) -> None:
    assert refused(tmp_path, value) == ("request_shape", "unsupported_feature")


@pytest.mark.parametrize(
    "value",
    [
        {"segments": [interest()], "metrics": ["interest"]},
        {"segments": [{"segment": "sum_amount"}], "metrics": ["sum_amount"]},
        {"segments": [{"segment": "sum_amount"}, interest()], "metrics": ["sum_amount"]},
        {"segments": [{"segment": "interest"}, {"segment": "sum_amount"}], "metrics": ["sum_amount"]},
    ],
)
def test_a_segment_or_metric_in_the_wrong_slot_refuses_wrong_kind_before_binding(tmp_path: Path, value: dict) -> None:
    assert refused(tmp_path, value) == ("references", "wrong_kind")


def test_an_unknown_preset_is_a_reference_refusal(tmp_path: Path) -> None:
    value = {
        "segments": [{"segment": "interest", "preset": "nosuch", "params": {"topic": JAZZ}}],
        "metrics": ["sum_amount"],
    }
    assert refused(tmp_path, value) == ("references", "unknown_preset")


@pytest.mark.parametrize(
    ("params", "expected"),
    [([], ("request_shape", "invalid_shape")), ({"topic": JAZZ, "missing": 1}, ("request_shape", "undeclared_field"))],
)
def test_params_shape_and_names_are_request_shape_refusals(tmp_path: Path, params: object, expected: tuple) -> None:
    value = {"segments": [{"segment": "interest", "params": params}], "metrics": ["sum_amount"]}
    assert refused(tmp_path, value) == expected


def test_ungrouped_member_count_reads_the_class_and_the_count_read_is_unchanged(tmp_path: Path) -> None:
    """A measure-route member count reads the declared class; the members/count profile's count read keeps
    its text (the identity tests pin it), and both answer the same 2 members here."""
    metrics, sources, catalog = write_fixture(tmp_path)
    result = execute_measure(metrics, sources, catalog, request("member_count"))
    count = compile_request(
        metrics, sources, {"conditions": [{"metric": "interest", "params": {"topic": JAZZ}}], "read": "count"}
    )
    assert (result["status"], result["value"]) == ("ok", 2)
    assert CUSTOMER in str(result["query"]) and CUSTOMER not in count.query
