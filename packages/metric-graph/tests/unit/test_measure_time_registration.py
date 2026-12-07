# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A fact with two time values: the relationship registration probes cover the declared
time fields, so a time predicate the data shows is not functional is demoted and a ranged or time-grouped read
refuses fan_out_refused, instead of including O2 through its in-range second value."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import MEASURES
from test_measure_time import ORDER_TS, Q2, fixture, outcome, read

from coa_metric_graph.measure_registration import register_measures
from coa_metric_graph.measure_runtime import execute_measure

FAN_OUT = ("refused", "composition", "fan_out_refused", None)


@pytest.mark.parametrize(
    "request_",
    [read("sum_london", Q2), {"segments": [{"segment": "buyers"}], "metrics": ["sum_london"],
                              "groupBy": [{"field": "orders.order_ts", "grain": "MONTH"}]}],
)  # fmt: skip
def test_a_time_predicate_with_two_values_is_demoted_at_registration(
    tmp_path: Path, request_: dict[str, object]
) -> None:
    paths = fixture(tmp_path, variant="TIMES_TWO_TS")
    registration = register_measures(*paths)
    assert [(w.predicate, w.declaration) for w in registration.warnings] == [(ORDER_TS, "functional")]
    assert outcome(execute_measure(*paths, request_, registration=registration)) == FAN_OUT


def test_functional_time_values_register_cleanly(tmp_path: Path) -> None:
    paths = fixture(tmp_path)
    registration = register_measures(*paths)
    assert registration.warnings == ()
    assert outcome(execute_measure(*paths, read("sum_london", Q2), registration=registration)) == "130.00"


@pytest.mark.parametrize(("metric", "grouped"), [("sum_london", False), ("sum_london", True)])
def test_two_time_values_are_detected_without_a_registration(tmp_path: Path, metric: str, grouped: bool) -> None:
    """The query itself sees the second value, so no registration is needed."""
    extra = {"groupBy": [{"field": "region"}]} if grouped else {}
    result = execute_measure(*fixture(tmp_path, variant="TIMES_TWO_TS"), read(metric, Q2, **extra))
    assert outcome(result) == ("refused", "execution", "fan_out_detected", None)


LONDON = {"timeDimension": "orders.order_ts", "timezone": "Europe/London", "timeSemantics": "EVENT"}


@pytest.mark.parametrize("metric", ["count_london", "products_london"])
@pytest.mark.parametrize("variant", ["TIMES", "TIMES_TWO_TS"])
def test_counts_detect_two_time_values_without_a_registration(tmp_path: Path, metric: str, variant: str) -> None:
    """COUNT and COUNT DISTINCT see the second time value too."""
    measures = MEASURES["measures"]  # type: ignore[index]
    paths = fixture(tmp_path, variant=variant, count_london={**measures["order_count"], **LONDON},
                    products_london={**measures["product_count"], **LONDON})  # fmt: skip
    clean = {"count_london": 3, "products_london": 2}  # O1, O3 and O5 in Q2: products P1 and P2
    expected = clean[metric] if variant == "TIMES" else FAN_OUT_DETECTED
    assert outcome(execute_measure(*paths, read(metric, Q2))) == expected


FAN_OUT_DETECTED = ("refused", "execution", "fan_out_detected", None)
