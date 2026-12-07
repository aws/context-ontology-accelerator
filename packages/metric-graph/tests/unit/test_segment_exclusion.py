# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Exclusion on graph: segments[].polarity "include" (default) | "exclude", as on SQL.

An excluded segment is AND-ed as FILTER NOT EXISTS, only inside an AND group beside at least one included segment,
while COA_ALLOW_EXCLUSION is on (default; off, false or 0 turn it off). Otherwise the call refuses
request_shape/unsupported_feature with 0 executions; an unknown polarity refuses not_in_enum. The guards admit exactly
the registered NOT EXISTS form. Grouped member counts with an exclusion stay refused (unsupported_feature), like OR.
Fixture: buyers = C1, C2, C3; jazz = C1, C2; soccer = C1; C1 West O1 100 + O2 50, C2 East O3 30 (O5 no amount),
C3 West O4 20.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from cohort_support import cohort
from measure_support import ID, interest, write_fixture

from coa_metric_graph import measure_cohort, measure_runtime
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

BUYERS = {"segment": "buyers"}
JAZZ = interest()
NOT_SOCCER = {**interest(ID + "soccer"), "polarity": "exclude"}
NOT_JAZZ = {**interest(), "polarity": "exclude"}
UNSERVED = ("refused", "request_shape", "unsupported_feature")


def outcome(result: dict[str, object]) -> object:
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    if "members" in result:
        return [item["value"].rsplit("/", 1)[1] for item in result["members"]]  # type: ignore[union-attr]
    return result.get("value", result.get("groups"))


def run(tmp_path: Path, segments: list[dict[str, object]], **extra: object) -> object:
    request = {"segments": segments, **({"metrics": ["sum_amount"]} if "read" not in extra else {}), **extra}
    return outcome(execute_measure(*write_fixture(tmp_path), request))


@pytest.mark.parametrize(
    ("segments", "extra", "expected"),
    [
        ([BUYERS, NOT_SOCCER], {}, "50.00"),  # C2, C3
        ([JAZZ, NOT_SOCCER], {}, "30.00"),  # C2
        ([BUYERS, NOT_JAZZ], {"metrics": ["order_count"]}, 1),  # C3
        ([BUYERS, NOT_SOCCER], {"groupBy": [{"field": "region"}]},
         [{"key": "East", "value": "30.00"}, {"key": "West", "value": "20.00"}]),
        ([BUYERS, NOT_SOCCER], {"metrics": ["member_count"]}, 2),
        ([BUYERS, NOT_SOCCER], {"read": "members", "maxMembers": 10}, ["C2", "C3"]),
        ([JAZZ, NOT_SOCCER], {"read": "members", "maxMembers": 10}, ["C2"]),
        ([{**BUYERS, "polarity": "include"}, NOT_SOCCER], {"metrics": ["member_count"]}, 2),
    ],
)  # fmt: skip
def test_an_excluded_segment_removes_its_members(
    tmp_path: Path, segments: list[dict[str, object]], extra: dict[str, object], expected: object
) -> None:
    assert run(tmp_path, segments, **extra) == expected


@pytest.mark.parametrize("extra", [{}, {"metrics": ["member_count"]}, {"read": "members", "maxMembers": 10}])
@pytest.mark.parametrize(
    "segments_logic",
    [([NOT_SOCCER], "AND"), ([NOT_SOCCER, NOT_JAZZ], "AND"), ([BUYERS, NOT_SOCCER], "OR")],
)
def test_an_exclusion_needs_an_and_group_with_an_included_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict[str, object], segments_logic: tuple[list, str]
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    monkeypatch.setattr(measure_runtime, "deadline_rows", lambda *args: calls.append(args))
    segments, logic = segments_logic
    assert (run(tmp_path, segments, segmentLogic=logic, **extra), calls) == (UNSERVED, [])


@pytest.mark.parametrize("flag", ["off", "false", "0", "OFF"])
def test_the_flag_turns_exclusion_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", flag)
    assert run(tmp_path, [BUYERS, NOT_SOCCER]) == UNSERVED
    (tmp_path / "m").mkdir()
    assert run(tmp_path / "m", [BUYERS, NOT_SOCCER], read="members", maxMembers=10) == UNSERVED


def test_an_unknown_polarity_refuses_not_in_enum(tmp_path: Path) -> None:
    assert run(tmp_path, [BUYERS, {**JAZZ, "polarity": "maybe"}]) == ("refused", "request_shape", "not_in_enum")


def test_a_grouped_member_count_with_an_exclusion_is_answered(tmp_path: Path) -> None:
    """The by-DMA NOT question's shape: buyers C1, C2, C3 but not soccer fans (C1) by region: C2 East, C3 West."""
    request = {"segments": [BUYERS, NOT_SOCCER], "metrics": ["member_count"], "groupBy": [{"field": "region"}]}
    result = execute_measure(*write_fixture(tmp_path), request)
    assert (result["status"], result["groups"]) == ("ok", [{"key": "East", "value": 1}, {"key": "West", "value": 1}])


def test_the_measure_guard_binds_the_exclusion(tmp_path: Path) -> None:
    paths = write_fixture(tmp_path)
    excluded = compile_measure(*paths, {"segments": [BUYERS, NOT_SOCCER], "metrics": ["sum_amount"]})
    plain = compile_measure(*paths, {"segments": [BUYERS, interest(ID + "soccer")], "metrics": ["sum_amount"]})
    assert "FILTER NOT EXISTS" in excluded.query  # type: ignore[union-attr]
    for spec_of, text in ((excluded, excluded.query.replace("FILTER NOT EXISTS", "FILTER EXISTS")),  # type: ignore[union-attr]
                          (plain, excluded.query)):  # type: ignore[union-attr]  # fmt: skip
        with pytest.raises(AdmissionError):
            guard_measure_query(text, spec_of.spec, spec_of.source)  # type: ignore[union-attr]


@pytest.mark.parametrize("extra", [{"metrics": ["member_count"]}, {"read": "members", "maxMembers": 10}])
def test_the_cohort_guard_binds_the_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict[str, object]
) -> None:
    render = measure_cohort.render_cohort

    def dropped(*args: object, **kwargs: object) -> str:
        return render(*args, **kwargs).replace("FILTER NOT EXISTS", "FILTER EXISTS")  # type: ignore[arg-type]

    monkeypatch.setattr(measure_cohort, "render_cohort", dropped)
    result = cohort(write_fixture(tmp_path), {"segments": [BUYERS, NOT_SOCCER], **extra})  # the cohort route
    assert outcome(result) == ("refused", "guard", "unsupported_query")
