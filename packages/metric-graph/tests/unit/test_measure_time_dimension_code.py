# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A metric whose time dimension is not a declared time field refuses schema_validation when the catalog loads, with
its path and rule, as the reference time cases expect; the stage stays definition."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_measure_definition_refusals import SUM, TIME, refusal, with_measure
from test_measure_time import Q2, fixture, read

from coa_metric_graph.measure_runtime import execute_measure

LOCATED = ("refused", "definition", "schema_validation", "/measures/bad/timeDimension", "measure.time-dimension")


@pytest.mark.parametrize(
    "dimension",
    [
        "orders.order_ts",  # a field name with no time-field declaration (as orders.channel)
        "region",  # a declared dimension that is not a time field (as orders.amount)
        "orders.nosuch",
    ],
)
def test_a_time_dimension_outside_the_declared_time_fields_refuses_schema_validation(
    tmp_path: Path, dimension: str
) -> None:
    assert refusal(tmp_path, **with_measure("bad", {**SUM, **TIME, "timeDimension": dimension})) == LOCATED


def test_control_a_declared_time_field_is_admitted(tmp_path: Path) -> None:
    assert execute_measure(*fixture(tmp_path), read("sum_london", Q2))["status"] == "ok"
