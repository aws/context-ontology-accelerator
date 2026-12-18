# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A number parameter may state its comparison: ``{"operator": op, "value": v}`` (eq, gt, gte, lt, lte, between).

The segment's comparison of that parameter is rendered the caller's way (between as >= low and <= high), on every
read shape, and the guards bind it: a query that compares the declared way, or drops a bound, is refused.
Fixture jazz scores: C1 0.9 and 0.6, C2 0.8; interested_in compares ``?score >= ?threshold``.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from pathlib import Path

import pytest
from cohort_support import cohort
from measure_support import AFFINITY, ID, JAZZ, SCORE, SEGMENTS, TARGET, XSD, interest, request, write_fixture

DECIMAL = XSD + "decimal"

from coa_metric_graph import measure_cohort
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError


def jazz(operator: str, value: object) -> dict[str, object]:
    return {"segment": "interested_in", "params": {"topic": JAZZ, "threshold": {"operator": operator, "value": value}}}


COUNTS = [
    ("gte", 0.75, 2),
    ("gt", 0.85, 1),
    ("lt", 0.7, 1),
    ("lte", 0.8, 2),
    ("eq", 0.8, 1),
    ("between", [0.7, 0.85], 1),
    ("between", [0.55, 0.65], 1),
]


@pytest.mark.parametrize(("operator", "value", "count"), COUNTS)
def test_a_stated_operator_is_the_comparison(tmp_path: Path, operator: str, value: object, count: int) -> None:
    paths = write_fixture(tmp_path)
    answer = execute_measure(*paths, request("member_count", jazz(operator, value)))
    assert answer["value"] == count, answer


def test_a_stated_operator_holds_under_or_and_not(tmp_path: Path) -> None:
    paths = write_fixture(tmp_path)
    either = {
        "segments": [jazz("gt", 0.85), interest(ID + "soccer")],
        "segmentLogic": "OR",
        "metrics": ["member_count"],
    }
    assert execute_measure(*paths, either)["value"] == 1  # C1 both ways
    other = {"segments": [interest(), {**jazz("gt", 0.85), "polarity": "exclude"}], "metrics": ["member_count"]}
    assert execute_measure(*paths, other)["value"] == 1  # C2: jazz, no score above 0.85


@pytest.mark.parametrize(
    ("operator", "value", "tamper"),
    [
        ("gt", 0.85, lambda q: q.replace(" > ", " >= ")),
        ("lt", 0.7, lambda q: q.replace(" < ", " >= ")),
        ("between", [0.7, 0.85], lambda q: q.replace(" <= ", " < ")),
    ],
)
def test_the_measure_guard_binds_the_stated_operator(
    tmp_path: Path, operator: str, value: object, tamper: Callable[[str], str]
) -> None:
    paths = write_fixture(tmp_path)
    item = compile_measure(*paths, request("sum_amount", jazz(operator, value), group_by="region"))
    query = tamper(item.query)
    assert query != item.query
    guard_measure_query(item.query, item.spec, item.source)
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "final_query_shape")


def test_the_cohort_guard_binds_the_stated_operator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"segments": [jazz("gt", 0.85), interest(ID + "soccer")], "segmentLogic": "OR", "read": "count"}
    paths = write_fixture(tmp_path)
    assert cohort(paths, calls)["count"] == 1
    render = measure_cohort.render_either
    monkeypatch.setattr(measure_cohort, "render_either", lambda *args: render(*args).replace(" > ", " >= "))
    result = cohort(paths, calls)
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", "guard", "unsupported_query")


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"topic": {"operator": "gt", "value": JAZZ}}, "not_in_enum"),
        ({"topic": JAZZ, "threshold": {"operator": "like", "value": 0.5}}, "not_in_enum"),
        ({"topic": JAZZ, "threshold": {"operator": "between", "value": [0.5]}}, "invalid_shape"),
        ({"topic": JAZZ, "threshold": {"operator": "gt", "value": [0.5]}}, "invalid_shape"),
        ({"topic": JAZZ, "threshold": {"operator": "between", "value": [0.5, 2]}}, "out_of_bounds"),
        ({"topic": JAZZ, "threshold": {"operator": "between", "value": [0.85, 0.7]}}, "invalid_shape"),
    ],
)
def test_a_stated_operator_outside_its_parameter_is_refused(tmp_path: Path, params: dict, code: str) -> None:
    paths = write_fixture(tmp_path)
    answer = execute_measure(*paths, request("member_count", {"segment": "interested_in", "params": params}))
    assert (answer["status"], answer["code"]) == ("refused", code), answer


def flipped() -> dict[str, object]:
    segment = copy.deepcopy(next(s for s in SEGMENTS if s["name"] == "interested_in"))
    segment["name"] = "flipped"
    segment["body"] = str(segment["body"]).replace("FILTER (?score >= ?threshold)", "FILTER (?threshold <= ?score)")
    return segment


@pytest.mark.parametrize(("operator", "value", "count"), COUNTS)
def test_a_stated_operator_reads_a_parameter_written_on_the_left(
    tmp_path: Path, operator: str, value: object, count: int
) -> None:
    paths = write_fixture(tmp_path, extra_segments=(flipped(),))
    entry = jazz(operator, value) | {"segment": "flipped"}
    assert execute_measure(*paths, request("member_count", entry))["value"] == count


SCORED = {  # the parameter is a triple object: equality, unless the caller states another comparison
    "queryBackend": "SPARQL",
    "dataSourceId": "fm",
    "memberKey": "?member",
    "name": "scored",
    "body": f"?member <{AFFINITY}> ?helper .\n?helper <{TARGET}> <{JAZZ}> .\n?helper <{SCORE}> ?score .",
    "parameters": {
        "score": {"type": "number", "minimum": 0, "maximum": 1, "binding": {"kind": "literal", "datatype": DECIMAL}}
    },
}
SCORED_COUNTS = [("gt", 0.5, 2), ("lt", 0.95, 2), ("between", [0.5, 1], 2), ("gt", 0.85, 1), ("eq", 0.8, 1)]


def scored(operator: str, value: object) -> dict[str, object]:
    return {"segment": "scored", "params": {"score": {"operator": operator, "value": value}}}


@pytest.mark.parametrize(("operator", "value", "count"), SCORED_COUNTS)
def test_a_stated_operator_on_a_triple_object_parameter_is_the_comparison(
    tmp_path: Path, operator: str, value: object, count: int
) -> None:
    paths = write_fixture(tmp_path, extra_segments=(SCORED,))  # jazz scores: C1 0.9 and 0.6, C2 0.8
    assert execute_measure(*paths, request("member_count", scored(operator, value)))["value"] == count
    either = {"segments": [scored(operator, value), interest(ID + "nothing")], "segmentLogic": "OR", "read": "count"}
    assert cohort(paths, either)["count"] == count  # the cohort route's OR union
