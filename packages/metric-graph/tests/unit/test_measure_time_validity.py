# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Ill-formed time values never drop silently from a range.

A qualifying fact whose time value is not of the field's declared form (an offset-less value on an offset field, a
string or a date on a dateTime field, an ill-typed lexical form, an offset on a localValues field) refuses QD-2 at
execution, the time-grouping path driven by the data: London Q2 on TIMES is 130.00, never 100.00 with O3 dropped."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_measure_time import APRIL, Q2, fixture, outcome, read

from coa_metric_graph.measure_runtime import execute_measure

QD2 = ("refused", "execution", "time_not_queryable", None)


@pytest.mark.parametrize("variant", ["TIMES_NO_OFFSET", "TIMES_STRING", "TIMES_DATE", "TIMES_ILL"])
@pytest.mark.parametrize("grouped", [False, True])
def test_an_ill_formed_time_value_refuses_instead_of_dropping(tmp_path: Path, variant: str, grouped: bool) -> None:
    extra = {"groupBy": [{"field": "region"}]} if grouped else {}
    assert outcome(execute_measure(*fixture(tmp_path, variant=variant), read("sum_london", Q2, **extra))) == QD2


@pytest.mark.parametrize("variant", ["TIMES_NO_OFFSET", "TIMES_ILL"])
def test_an_ill_formed_value_outside_the_range_still_refuses(tmp_path: Path, variant: str) -> None:
    january = {"start": "2026-01-01", "end": "2026-02-01"}  # O3's intended April instant is outside
    assert outcome(execute_measure(*fixture(tmp_path, variant=variant), read("sum_london", january))) == QD2


def test_an_offset_on_a_local_values_field_refuses(tmp_path: Path) -> None:
    result = execute_measure(
        *fixture(tmp_path, "Europe/London", variant="TIMES_LOCAL_OFFSET"), read("sum_local", APRIL)
    )
    assert outcome(result) == QD2


@pytest.mark.parametrize(("metric", "expected"), [("sum_london", "130.00"), ("count_date", 3)])
def test_well_formed_values_are_answered(tmp_path: Path, metric: str, expected: object) -> None:
    time_range = Q2 if metric == "sum_london" else APRIL
    assert outcome(execute_measure(*fixture(tmp_path), read(metric, time_range))) == expected
