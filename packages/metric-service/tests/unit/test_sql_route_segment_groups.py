# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On the EvaluateMetrics SQL route, one level of grouping, end to end on the SQL affinity demo.

The handler, the governed importer and tier1's compiler as deployed; the demo tables in an in-memory engine
(test_affinity_sql_demo). C1 Q2 counts what data.json says, with one statement; the graph route serves
segmentGroups too, through its own compiler.
"""

from __future__ import annotations

import copy

import pytest
from coa_metrics.api import evaluate_metrics

from .test_affinity_sql_demo import ID, _above, _answer, _condition
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

Q2 = {
    "segmentLogic": "AND",
    "segments": [_condition("genre", "news", "0.5", exclude=True)],
    "segmentGroups": [
        {"logic": "OR", "segments": [_condition("app", "youtube", "0.8"), _condition("genre", "sports", "0.5")]}
    ],
}


def test_both_routes_serve_groups_once_both_compilers_landed() -> None:
    """The graph build turned the graph route on beside the SQL route."""
    assert evaluate_metrics.SQL_SERVES_SEGMENT_GROUPS is True
    assert evaluate_metrics.GRAPH_SERVES_SEGMENT_GROUPS is True


def test_c1_q2_counts_what_the_data_says_in_one_statement() -> None:
    expected = len(
        (_above("app", "youtube", "0.8") | _above("genre", "sports", "0.5")) - _above("genre", "news", "0.5")
    )
    assert expected == 15
    answer, engine = _answer(Q2)
    assert (answer["status"], answer["value"], len(engine.statements)) == ("ok", expected, 1), answer
    assert answer["query"] == engine.statements[0]


def test_a_flat_spelling_of_a_group_is_still_refused_typed() -> None:
    same_logic = {**Q2, "segmentGroups": [{**Q2["segmentGroups"][0], "logic": "AND"}]}
    answer, engine = _answer(same_logic)
    assert (answer["status"], answer["code"], engine.statements) == ("refused", "unsupported_composition", [])


@pytest.mark.parametrize("compile_only", [False, True])
@pytest.mark.parametrize("revision", [1, 1.0, None, 999999])
def test_group_segment_revision_pins(compile_only: bool, revision: int | float | None) -> None:
    call = copy.deepcopy(Q2)
    call["segmentGroups"][0]["segments"][1]["expectedRevision"] = revision
    answer, engine = _answer(call, compile_only=compile_only)
    if revision in (None, 1):
        assert answer["status"] == "ok", answer
        assert len(engine.statements) == int(not compile_only)
    else:
        assert (answer["status"], answer.get("code"), engine.statements) == ("refused", "revision_mismatch", [])
        assert "query" not in answer
        if not compile_only:
            assert answer["answerExecutions"] == 0


GROUP_ONLY = [
    ("app", "youtube", "0.8"),
    ("genre", "sports", "0.5"),
    ("app", "youtube_tv", "0.8"),
    ("genre", "news", "0.5"),
]


@pytest.mark.parametrize("outer,inner", [("AND", "OR"), ("OR", "AND")])
@pytest.mark.parametrize("read", ["count", "members"])
@pytest.mark.parametrize("explicit_empty", [False, True])
def test_group_only_reads_match_the_data(outer: str, inner: str, read: str, explicit_empty: bool) -> None:
    first, second, third, fourth = [_above(*condition) for condition in GROUP_ONLY]
    expected = (first | second) & (third | fourth) if outer == "AND" else (first & second) | (third & fourth)
    assert expected
    conditions = [_condition(*condition) for condition in GROUP_ONLY]
    call = {
        "read": read,
        "segmentLogic": outer,
        "segmentGroups": [{"logic": inner, "segments": contents} for contents in (conditions[:2], conditions[2:])],
    }
    if explicit_empty:
        call["segments"] = []
    if read == "members":
        call["maxMembers"] = 40
    answer, engine = _answer(call)
    assert (answer["status"], len(engine.statements)) == ("ok", 1), answer
    if read == "count":
        assert answer["value"] == len(expected)
    else:
        assert sorted(member["value"] for member in answer["members"]) == sorted(f"{ID}hh/{hh}" for hh in expected)


def test_a_group_revision_must_be_an_integer() -> None:
    call = copy.deepcopy(Q2)
    call["segmentGroups"][0]["segments"][1]["expectedRevision"] = True
    answer, engine = _answer(call)
    assert (answer["status"], answer.get("code"), engine.statements) == ("refused", "invalid_shape", [])


def test_a_malformed_group_keeps_its_shape_refusal() -> None:
    call = {**Q2, "segmentGroups": [{"logic": "OR", "segments": [None]}]}
    answer, engine = _answer(call)
    assert (answer["status"], answer.get("code"), engine.statements) == ("refused", "invalid_shape", [])
