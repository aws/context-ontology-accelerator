# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A source whose engine stores xsd:dateTime as UTC instants refuses local wall-clock time queries.

Neptune 1.4.8.1 reads a stored "2026-04-01T00:30:00" back as "2026-04-01T00:30:00.000Z" (NEPTUNE_RUN_20261020), so a
localValues field's wall-clock times cannot be told from UTC instants. A source declaring datetime_storage "utc"
refuses ranges and grains over such fields with query_semantics/time_not_queryable before execution; fields whose
values carry an offset still answer, and the default ("lexical", as RDFLib keeps them) is unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_measure_time import APRIL, fixture, outcome, read

from coa_metric_graph import measure_runtime

NOT_QUERYABLE = ("refused", "query_semantics", "time_not_queryable", None)


def declared(paths: tuple[Path, Path, Path], storage: object) -> tuple[Path, Path, Path]:
    raw = json.loads(paths[1].read_text())
    raw["sources"]["fm"]["datetime_storage"] = storage
    paths[1].write_text(json.dumps(raw))
    return paths


GRAIN = {"segments": [{"segment": "buyers"}], "metrics": ["sum_local"],
         "groupBy": [{"field": "orders.order_local_ts", "grain": "MONTH"}]}  # fmt: skip


@pytest.mark.parametrize("request_", [read("sum_local", APRIL), GRAIN])  # a range and a grain on Neptune; a grain
def test_local_wall_clock_times_refuse_on_a_utc_storage_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_: dict[str, object]
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    paths = declared(fixture(tmp_path, "Europe/London"), "utc")
    assert (outcome(measure_runtime.execute_measure(*paths, request_)), calls) == (NOT_QUERYABLE, [])


@pytest.mark.parametrize("request_", [read("sum_london", APRIL), read("sum_utc", APRIL)])
def test_offset_carrying_times_answer_as_before_on_a_utc_storage_source(
    tmp_path: Path, request_: dict[str, object]
) -> None:
    (tmp_path / "utc").mkdir()
    lexical = measure_runtime.execute_measure(*declared(fixture(tmp_path, "Europe/London"), "lexical"), request_)
    utc = measure_runtime.execute_measure(*declared(fixture(tmp_path / "utc", "Europe/London"), "utc"), request_)
    assert lexical["status"] == "ok" and outcome(utc) == outcome(lexical)


def test_the_default_lexical_storage_reads_local_values_in_the_stored_zone(tmp_path: Path) -> None:
    paths = declared(fixture(tmp_path, "Europe/London"), "lexical")
    assert outcome(measure_runtime.execute_measure(*paths, read("sum_local", APRIL))) == "50.00"  # as today


@pytest.mark.parametrize("storage", ["UTC", "local", 1, True])
def test_the_storage_declaration_is_lexical_or_utc(tmp_path: Path, storage: object) -> None:
    paths = declared(fixture(tmp_path, "Europe/London"), storage)
    result = measure_runtime.execute_measure(*paths, read("sum_london", APRIL))
    assert (result["status"], result["stage"], result["code"]) == ("refused", "configuration", "invalid_type")
