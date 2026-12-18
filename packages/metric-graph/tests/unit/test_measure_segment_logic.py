# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""1-8 segment conditions in one flat AND/OR group on measure reads.

A request carries segments[] (1 to the catalog's maxSegments, default 8) and an optional segmentLogic "AND" | "OR"
(default AND); filters stay AND-ed outside the group, and each condition only filters members. AND keeps one
FILTER EXISTS per segment (existing texts byte-identical); OR renders one FILTER (EXISTS {...} || EXISTS {...}), and the
guard admits exactly that registered group. Fixture (measure_support): jazz interest = C1, C2; soccer interest = C1;
interested_in(jazz, 0.75) = C1 (0.9), C2 (0.8); buyers = C1, C2, C3; C1 O1 100 + O2 50, C2 O3 30 + O5 (no amount),
C3 O4 20; C1 and C3 West, C2 East.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from cohort_support import without_class_anchor
from measure_support import ID, JAZZ, MEASURES, XSD, interest, write_fixture

from coa_metric_graph import measure_runtime
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

GOLDEN = Path(__file__).resolve().parents[1] / "fixtures" / "measure_and_segments_golden.json"
BUYERS = {"segment": "buyers"}
SOCCER_FANS = interest(ID + "soccer")
JAZZ_075 = {"segment": "interested_in", "params": {"topic": JAZZ, "threshold": 0.75}}


def answer(tmp_path: Path, segments: list[dict[str, object]], logic: str | None = None, **extra: object) -> object:
    request = {"segments": segments, "metrics": ["sum_amount"], **extra}
    if logic is not None:
        request["segmentLogic"] = logic
    result = execute_measure(*write_fixture(tmp_path), request)
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    return result.get("value", result.get("groups"))


@pytest.mark.parametrize(
    ("segments", "logic", "expected"),
    [
        ([interest(), SOCCER_FANS, BUYERS], "AND", "150.00"),  # C1
        ([interest(), SOCCER_FANS, BUYERS], None, "150.00"),  # AND is the default
        ([SOCCER_FANS, JAZZ_075], "OR", "180.00"),  # C1, C2
        ([SOCCER_FANS, BUYERS], "OR", "200.00"),  # C1, C2, C3
        ([SOCCER_FANS, interest(), JAZZ_075], "OR", "180.00"),
        ([interest()] * 8, "AND", "180.00"),
        ([SOCCER_FANS] * 7 + [BUYERS], "OR", "200.00"),
        ([SOCCER_FANS], "OR", "150.00"),  # one condition: the logic changes nothing
    ],
)
def test_a_flat_group_of_conditions_filters_members(
    tmp_path: Path, segments: list[dict[str, object]], logic: str | None, expected: object
) -> None:
    assert answer(tmp_path, segments, logic) == expected


def test_or_by_region_and_or_fact_count(tmp_path: Path) -> None:
    groups = answer(tmp_path, [SOCCER_FANS, JAZZ_075], "OR", groupBy=[{"field": "region"}])
    assert groups == [{"key": "East", "value": "30.00"}, {"key": "West", "value": "150.00"}]
    request = {"segments": [SOCCER_FANS, JAZZ_075], "segmentLogic": "OR", "metrics": ["order_count"]}
    (tmp_path / "count").mkdir()
    assert execute_measure(*write_fixture(tmp_path / "count"), request)["value"] == 4  # O1, O2, O3, O5


def test_filters_stay_anded_outside_the_or_group(tmp_path: Path) -> None:
    catalog = copy.deepcopy(MEASURES)
    catalog["filterable"] = {"region": {"predicate": MEASURES["dimensions"]["region"]["predicate"],  # type: ignore[index]
                                        "subject": "member", "datatype": XSD + "string"}}  # fmt: skip
    request = {"segments": [SOCCER_FANS, JAZZ_075], "segmentLogic": "OR", "metrics": ["sum_amount"],
               "filters": [{"field": "region", "op": "EQ", "value": "East"}]}  # fmt: skip
    assert execute_measure(*write_fixture(tmp_path, measures=catalog), request)["value"] == "30.00"  # C2 only


def test_more_conditions_than_the_ceiling_refuse_before_any_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    assert answer(tmp_path, [interest()] * 9, "AND") == ("refused", "request_shape", "unsupported_composition")
    catalog = {**copy.deepcopy(MEASURES), "maxSegments": 3}
    request = {"segments": [interest()] * 4, "metrics": ["sum_amount"]}
    (tmp_path / "three").mkdir()
    result = execute_measure(*write_fixture(tmp_path / "three", measures=catalog), request)
    assert (result["status"], result["code"], calls) == ("refused", "unsupported_composition", [])


@pytest.mark.parametrize("value", [0, 100, True, "8"])
def test_the_ceiling_is_a_validated_catalog_setting(tmp_path: Path, value: object) -> None:
    catalog = {**copy.deepcopy(MEASURES), "maxSegments": value}
    result = execute_measure(
        *write_fixture(tmp_path, measures=catalog), {"segments": [interest()], "metrics": ["sum_amount"]}
    )
    assert (result["status"], result["stage"], result["code"]) == ("refused", "definition", "bad_definition")


@pytest.mark.parametrize(
    ("logic", "code"), [("XOR", "not_in_enum"), ("and", "not_in_enum"), ("NOT", "not_in_enum"), (1, "invalid_type")]
)  # a non-string is invalid_type
def test_segment_logic_is_and_or_or(tmp_path: Path, logic: object, code: str) -> None:
    assert answer(tmp_path, [interest(), BUYERS], logic) == ("refused", "request_shape", code)  # type: ignore[arg-type]


def test_or_on_a_grouped_member_count_is_answered(tmp_path: Path) -> None:
    """C1: served since the grouped coverage form takes EXISTS for OR; soccer fans C1, jazz >= 0.75 C1 and C2."""
    request = {"segments": [SOCCER_FANS, JAZZ_075], "segmentLogic": "OR", "metrics": ["member_count"],
               "groupBy": [{"field": "region"}]}  # fmt: skip
    result = execute_measure(*write_fixture(tmp_path), request)
    assert (result["status"], result["groups"]) == ("ok", [{"key": "East", "value": 1}, {"key": "West", "value": 1}])


def test_existing_and_texts_are_byte_identical(tmp_path: Path) -> None:
    golden = json.loads(GOLDEN.read_text())
    paths = write_fixture(tmp_path)
    for name, request in golden["requests"].items():
        query = compile_measure(*paths, request).query.replace(str(tmp_path), "<tmp>")  # type: ignore[union-attr]
        # the member-class rule adds only the class anchor
        assert without_class_anchor(query) == golden["queries"][name], name


def test_the_guard_binds_the_group_logic(tmp_path: Path) -> None:
    paths = write_fixture(tmp_path)
    either = compile_measure(
        *paths, {"segments": [SOCCER_FANS, BUYERS], "segmentLogic": "OR", "metrics": ["sum_amount"]}
    )
    both = compile_measure(*paths, {"segments": [SOCCER_FANS, BUYERS], "metrics": ["sum_amount"]})
    assert " || " in either.query and " || " not in both.query  # type: ignore[union-attr]
    for compiled, tampered in ((either, either.query.replace(" || ", " && ")), (both, either.query)):  # type: ignore[union-attr]
        with pytest.raises(AdmissionError):
            guard_measure_query(tampered, compiled.spec, compiled.source)  # type: ignore[union-attr]
