# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Local-field grains and UTC-equivalent zones.

A localValues field stored in UTC, grouped by a time grain, answers as it did before UTC-stored sources refused
local time ranges: its bucket bounds and its stored value are compared in the same typed form (UTC instants),
whether the value is offset-less (the lexical form RDFLib keeps) or carries Z (Neptune's read-back form), with or
without a range. A source declaring datetime_storage "utc" still refuses grains over local fields.
And every UTC-equivalent zone the catalog accepts
(UTC and the Etc/ aliases of UTC and GMT) is a stored-UTC zone. Local times: O1 2026-04-01T00:30, O2 2026-04-15T12:00
(C1, 150.00 together), O3 2026-05-02 (30.00), O4 2026-02-10 (20.00).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, available_timezones

import pytest
from test_graph_polarity_values_and_exclusion_flag import declared, neptune_shaped
from test_measure_time import APRIL, fixture, outcome, read

from coa_metric_graph import measure_time
from coa_metric_graph.measure_runtime import execute_measure

GRAIN = {"groupBy": [{"field": "orders.order_local_ts", "grain": "MONTH"}]}
ALL_MONTHS = [("2026-02", "20.00"), ("2026-04", "150.00"), ("2026-05", "30.00")]
UTC_ALIASES = sorted(
    name for name in available_timezones() if name.startswith("Etc/") and measure_time.zone(name) is not None
    and all(ZoneInfo(name).utcoffset(datetime(year, month, 1)) == timedelta(0)
            for year in (1900, 1970, 2026, 2100) for month in (1, 7))
)  # fmt: skip


@pytest.mark.parametrize(("time_range", "expected"), [(None, ALL_MONTHS), (APRIL, [("2026-04", "150.00")])])
@pytest.mark.parametrize("shape", ["lexical", "neptune"])
def test_a_stored_utc_grain_answers(tmp_path: Path, shape: str, time_range: object, expected: object) -> None:
    paths = fixture(tmp_path, "UTC")
    if shape == "neptune":
        neptune_shaped(paths)
    request = {**read("sum_local", time_range), **GRAIN} if time_range else {**read("sum_local", APRIL), **GRAIN}
    if time_range is None:
        request.pop("timeRange")
    assert outcome(execute_measure(*paths, request)) == expected


def test_a_utc_storage_source_still_refuses_a_local_grain(tmp_path: Path) -> None:
    paths = declared(fixture(tmp_path, "UTC"), "utc")
    request = {**read("sum_local", APRIL), **GRAIN}
    request.pop("timeRange")
    assert outcome(execute_measure(*paths, request)) == ("refused", "query_semantics", "time_not_queryable", None)


def test_the_utc_aliases_exist() -> None:
    assert {"Etc/UTC", "Etc/GMT", "Etc/GMT0", "Etc/GMT+0", "Etc/UCT", "Etc/Universal", "Etc/Zulu"} <= set(UTC_ALIASES)


@pytest.mark.parametrize("zone", UTC_ALIASES)
@pytest.mark.parametrize("storage", ["utc", "lexical"])
def test_every_utc_equivalent_zone_is_stored_utc(tmp_path: Path, zone: str, storage: str) -> None:
    paths = neptune_shaped(declared(fixture(tmp_path, zone), storage))
    assert outcome(execute_measure(*paths, read("sum_local", APRIL))) == "150.00"
