# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""m-1/m-2: refusal precedence does not depend on group-key order: identity first, then
validity, then duplicates, then missing values; a non-IRI member without a dimension value still refuses
invalid_member (the original 69c0e08 red fixture, restored)."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import request, write_fixture

from coa_metric_graph.measure_runtime import execute_measure


@pytest.mark.parametrize(
    ("variant", "metric", "group_by", "code"),
    [
        ("EAST_DUP_WEST_BNODE", "sum_amount", "region", "invalid_member"),
        ("EAST_DUP_WEST_BNODE", "sum_amount", None, "invalid_member"),
        ("EAST_DUP_WEST_NA", "sum_amount", "region", "invalid_measure_value"),
        ("EAST_DUP_WEST_NA", "sum_amount", None, "invalid_measure_value"),
        ("BNODE_MEMBER", "sum_amount", "region", "invalid_member"),
        ("BNODE_MEMBER", "sum_amount", None, "invalid_member"),
        ("BNODE_MEMBER", "member_count", "region", "invalid_member"),
    ],
)
def test_the_same_data_refuses_with_the_same_code_grouped_or_not(
    tmp_path: Path, variant: str, metric: str, group_by: str | None, code: str
) -> None:
    metrics, sources, catalog = write_fixture(tmp_path, variant)
    result = execute_measure(metrics, sources, catalog, request(metric, group_by=group_by))
    assert (result["status"], result["stage"], result["code"]) == ("refused", "execution", code)
