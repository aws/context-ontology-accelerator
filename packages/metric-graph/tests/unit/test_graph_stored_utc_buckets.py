# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A stored-UTC field's time buckets take only the declared form, and host zone trees are not zones.

A stored-UTC field grouped by a time grain compares a value as a UTC instant only when it has the declared form
(xsd:dateTime, the utc lexical pattern, castable). A value of any other datatype, a plain or language-tagged string,
or a custom datatype has no bucket, so the read refuses incomplete_dimension, as for every other zone; it is never read
as a UTC instant. zone() refuses the host's posix/ and right/ trees, as SQL accepts only UTC and Area/Location
names. Local times: O1 2026-04-01T00:30, O2 2026-04-15T12:00, O3 2026-05-02, O4 2026-02-10.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_graph_polarity_values_and_exclusion_flag import neptune_shaped
from test_measure_time import APRIL, fixture, outcome, read

from coa_metric_graph import measure_time
from coa_metric_graph.measure_runtime import execute_measure

GRAIN = {"groupBy": [{"field": "orders.order_local_ts", "grain": "MONTH"}]}
O2 = '"2026-04-15T12:00:00"^^xsd:dateTime'
ILL = {
    "plain": '"2026-04-15T12:00:00"',
    "xsd_string": '"2026-04-15T12:00:00"^^xsd:string',
    "language": '"2026-04-15T12:00:00"@en',
    "custom": '"2026-04-15T12:00:00"^^<http://example.org/londonWallClock>',
    "date_time_stamp": '"2026-04-15T12:00:00Z"^^xsd:dateTimeStamp',
}
INCOMPLETE = ("refused", "execution", "incomplete_dimension", None)


def grain_read(tmp_path: Path, zone: str, value: str, shape: str) -> object:
    paths = fixture(tmp_path, zone)
    if shape == "neptune":
        neptune_shaped(paths)
    trig = Path(json.loads(paths[1].read_text())["sources"]["fm"]["dataset_path"])
    text = trig.read_text()
    old = O2 if shape == "lexical" else '"2026-04-15T12:00:00.000Z"^^xsd:dateTime'
    assert old in text
    trig.write_text(text.replace(old, value))
    request = {**read("sum_local", APRIL), **GRAIN}
    request.pop("timeRange")
    return outcome(execute_measure(*paths, request))


@pytest.mark.parametrize("zone", ["UTC", "Etc/GMT", "Europe/London"])
@pytest.mark.parametrize("shape", ["lexical", "neptune"])
@pytest.mark.parametrize("name", sorted(ILL))
def test_an_ill_typed_value_on_a_grain_has_no_bucket(tmp_path: Path, name: str, shape: str, zone: str) -> None:
    assert grain_read(tmp_path, zone, ILL[name], shape) == INCOMPLETE


@pytest.mark.parametrize("name", ["posix/UTC", "posix/Etc/UTC", "right/UTC", "posix/Europe/London", "right/Etc/GMT"])
def test_host_trees_are_not_zones(name: str) -> None:
    assert measure_time.zone(name) is None


def test_a_host_tree_stored_zone_refuses_like_any_unknown_zone(tmp_path: Path) -> None:
    unknown = execute_measure(*fixture(tmp_path, "Mars/Olympus"), read("sum_local", APRIL))
    (tmp_path / "posix").mkdir()
    posix = execute_measure(*fixture(tmp_path / "posix", "posix/UTC"), read("sum_local", APRIL))
    assert posix["status"] == "refused" and (posix["stage"], posix["code"]) == (unknown["stage"], unknown["code"])
