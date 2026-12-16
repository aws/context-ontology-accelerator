# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A source policy that declares one time field as both xsd:date and xsd:dateTime is refused with the fix, because a
stored dateTime never equals a date and the field would silently match nothing. A field the read never uses is fine."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import ORDER_DATE, ORDER_TS, POLICY, REGION, XSD, write_fixture
from test_measure_as_of import AS_OF
from test_measure_as_of import read as as_of_read
from test_measure_time import APRIL, BUYERS, read, time_catalog

from coa_metric_graph import measure_members
from coa_metric_graph.measure_registration import register_measures
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.models import AdmissionError

MIXED = [XSD + "date", XSD + "dateTime"]
MIXED_MESSAGE = (
    f"Field 'orders.order_date' (predicate {ORDER_DATE}): source 'fm' declares both xsd:date and xsd:dateTime for it. "
    "Declare one type; use xsd:dateTime if values carry a time."
)


def files(tmp_path: Path, datatypes: list[str]) -> tuple[Path, Path, Path]:
    times = {ORDER_TS: {"functional": True, "datatypes": [XSD + "dateTime"]}}
    policy = {**POLICY, **times, ORDER_DATE: {"functional": True, "datatypes": datatypes}}
    return write_fixture(tmp_path, "TIMES", policy=policy, measures=time_catalog())


def test_a_read_of_a_mixed_date_field_is_refused_with_the_fix(tmp_path: Path) -> None:
    result = execute_measure(*files(tmp_path, MIXED), read("count_date", APRIL))
    assert (result["status"], result["stage"], result["code"]) == ("refused", "definition", "bad_definition")
    assert result["message"] == MIXED_MESSAGE


@pytest.mark.parametrize("datatypes", [[XSD + "date"], [XSD + "dateTime"]])
def test_a_policy_declaring_one_date_type_is_not_refused_for_mixing(tmp_path: Path, datatypes: list[str]) -> None:
    result = execute_measure(*files(tmp_path, datatypes), read("count_date", APRIL))
    assert (result["status"], result["value"]) == ("ok", 3)


def test_a_read_that_never_touches_the_mixed_field_is_answered(tmp_path: Path) -> None:
    unused = {"segments": [BUYERS], "metrics": ["order_count"]}
    assert execute_measure(*files(tmp_path, MIXED), unused)["status"] == "ok"


def test_registering_a_mixed_date_policy_refuses_with_the_fix(tmp_path: Path) -> None:
    with pytest.raises(AdmissionError) as raised:
        register_measures(*files(tmp_path, MIXED))
    assert raised.value.payload.message == MIXED_MESSAGE


def test_a_registered_single_type_policy_answers_a_read_that_never_touches_the_field(tmp_path: Path) -> None:
    paths = files(tmp_path, [XSD + "date"])
    registration = register_measures(*paths)
    unused = {"segments": [BUYERS], "metrics": ["order_count"]}
    assert execute_measure(*paths, unused, registration=registration)["status"] == "ok"


def test_a_metric_s_own_row_filter_on_a_mixed_field_is_refused_when_read_and_when_registering(tmp_path: Path) -> None:
    catalog = time_catalog()
    measures = catalog["measures"]
    assert isinstance(measures, dict)
    day = [{"predicate": ORDER_DATE, "literal": "2026-04-15", "datatype": XSD + "date"}]
    measures["on_day"] = {**measures["order_count"], "filters": day}
    times = {ORDER_TS: {"functional": True, "datatypes": [XSD + "dateTime"]}}
    policy = {**POLICY, **times, ORDER_DATE: {"functional": True, "datatypes": MIXED}}
    paths = write_fixture(tmp_path, "TIMES", policy=policy, measures=catalog)
    used = execute_measure(*paths, {"segments": [BUYERS], "metrics": ["on_day"]})
    assert used["code"] == "bad_definition"
    assert f"predicate {ORDER_DATE}" in used["message"]
    assert execute_measure(*paths, {"segments": [BUYERS], "metrics": ["order_count"]})["status"] == "ok"
    with pytest.raises(AdmissionError):
        register_measures(*paths)


def mixed_paths(tmp_path: Path, variant: str = "TIMES", **catalog_changes: object) -> tuple[Path, Path, Path]:
    catalog = {**time_catalog(sum_snapshot={**time_catalog()["measures"]["order_count"], **AS_OF}), **catalog_changes}  # type: ignore[index]
    times = {ORDER_TS: {"functional": True, "datatypes": [XSD + "dateTime"]}}
    policy = {**POLICY, **times, ORDER_DATE: {"functional": True, "datatypes": MIXED}}
    return write_fixture(tmp_path, variant, policy=policy, measures=catalog)


def test_a_mixed_date_field_used_as_a_grouping_dimension_is_refused(tmp_path: Path) -> None:
    paths = mixed_paths(tmp_path, dimensions={"day": {"predicate": ORDER_DATE}})
    grouped = {"segments": [BUYERS], "metrics": ["order_count"], "groupBy": [{"field": "day"}]}
    result = execute_measure(*paths, grouped)
    assert (result["status"], result["code"], result["message"]) == ("refused", "bad_definition", MIXED_MESSAGE)


def test_a_mixed_date_snapshot_field_is_refused(tmp_path: Path) -> None:
    result = execute_measure(*mixed_paths(tmp_path, "SNAPSHOTS"), as_of_read(None))
    assert (result["status"], result["code"], result["message"]) == ("refused", "bad_definition", MIXED_MESSAGE)


def member_filter_paths(tmp_path: Path, datatypes: list[str]) -> tuple[Path, Path, Path]:
    catalog = time_catalog()
    filterable = catalog["filterable"]
    assert isinstance(filterable, dict)
    filterable["placed_on"] = {"predicate": ORDER_DATE, "subject": "member", "datatype": XSD + "string"}
    filterable["region"] = {"predicate": REGION, "subject": "member", "datatype": XSD + "string"}
    policy = {**POLICY, ORDER_DATE: {"functional": True, "datatypes": datatypes}}
    return write_fixture(tmp_path, "TIMES", policy=policy, measures=catalog)


def test_a_filtered_members_read_on_a_mixed_date_field_is_refused(tmp_path: Path) -> None:
    paths = member_filter_paths(tmp_path, MIXED)
    filtered = {"segments": [BUYERS], "read": "members", "maxMembers": 10}
    on_day = {"field": "placed_on", "op": "EQ", "value": "2026-04-15"}
    with pytest.raises(AdmissionError) as raised:
        measure_members.compile_filtered_members(*paths, {**filtered, "filters": [on_day]}, 10)
    assert (raised.value.payload.stage, raised.value.payload.code) == ("definition", "bad_definition")
    assert raised.value.payload.message == MIXED_MESSAGE.replace("'orders.order_date'", "'placed_on'")
    by_region = {"field": "region", "op": "EQ", "value": "West"}
    assert measure_members.compile_filtered_members(*paths, {**filtered, "filters": [by_region]}, 10)
