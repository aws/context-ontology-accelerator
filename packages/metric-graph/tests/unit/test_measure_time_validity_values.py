# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Lexically well-formed but impossible time values, and time keys and snapshot dates of the wrong form, refuse QD-2
instead of answering ok."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_measure_as_of import as_of_fixture
from test_measure_as_of import read as as_of_read
from test_measure_time import APRIL, Q2, fixture, outcome, read

from coa_metric_graph.measure_runtime import execute_measure

QD2 = ("refused", "execution", "time_not_queryable", None)
SEPTEMBER = {"start": "2026-09-01", "end": "2026-10-01"}


@pytest.mark.parametrize("variant", ["DAY30", "HOUR25", "MONTH13", "MINUTE61", "OFFSET99"])
@pytest.mark.parametrize("grouped", [False, True])
def test_an_impossible_instant_refuses_a_range(tmp_path: Path, variant: str, grouped: bool) -> None:
    extra = {"groupBy": [{"field": "region"}]} if grouped else {}
    result = execute_measure(*fixture(tmp_path, variant=f"TIMES_TS_{variant}"), read("sum_london", Q2, **extra))
    assert outcome(result) == QD2


def test_an_impossible_date_refuses_a_range(tmp_path: Path) -> None:
    assert outcome(execute_measure(*fixture(tmp_path, variant="TIMES_DATE_DAY30"), read("sum_date", APRIL))) == QD2


@pytest.mark.parametrize("variant", ["DAY30", "ZONE", "DATETIME"])
def test_a_date_key_of_the_wrong_form_refuses_day_grouping(tmp_path: Path, variant: str) -> None:
    request = {"segments": [{"segment": "buyers"}], "metrics": ["sum_date"],
               "groupBy": [{"field": "orders.order_date", "grain": "DAY"}]}  # fmt: skip
    assert outcome(execute_measure(*fixture(tmp_path, variant=f"TIMES_DATE_{variant}"), request)) == QD2


@pytest.mark.parametrize(
    ("variant", "time_range"),
    [("STRING", SEPTEMBER), ("STRING_LATE", None), ("DATETIME", None), ("DAY30", None), ("DAY30", SEPTEMBER)],
)
def test_a_snapshot_date_of_the_wrong_form_refuses_an_as_of_read(
    tmp_path: Path, variant: str, time_range: object
) -> None:
    paths = as_of_fixture(tmp_path, variant=f"SNAPSHOTS_{variant}")
    assert outcome(execute_measure(*paths, as_of_read(time_range))) == QD2


@pytest.mark.parametrize(("variant", "expected"), [("TIMES", "130.00")])
def test_clean_values_still_answer(tmp_path: Path, variant: str, expected: str) -> None:
    assert outcome(execute_measure(*fixture(tmp_path, variant=variant), read("sum_london", Q2))) == expected
