# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A client's grouped graph call answers through the graph route.

The call is the note's JSON verbatim (its section 2, entity included), sent through
the EvaluateMetrics handler to the real graph engine on the local RDFLib demo seam. Expected values come from the demo's
data.json (strict >) and equal the SQL workspace's (reconcile): 15, by DMA 4/5/3/3; the SQL side's cross-check
call '(YouTube > 0.8 and not YouTube TV > 0.8) or sports > 0.5' = 18.
"""

from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any

import pytest

from .test_affinity_sql_demo import _condition
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_graph_route_stored_segments import DATA, EVALUATE_ROUTE, _send, demo_env  # noqa: F401  (fixture)
from .test_sql_route_segment_groups import GROUP_ONLY

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

ID = "https://example.test/affinity/id/"

# The segmentGroups request JSON.
Q2_WIRE: dict[str, Any] = {
    "entity": "household",
    "metrics": ["member_count"],
    "segmentLogic": "AND",
    "segments": [
        {
            "segment": "genreAffinity",
            "polarity": "exclude",
            "params": {"genre": "https://example.test/affinity/id/genre/news", "minScore": 0.5},
        }
    ],
    "segmentGroups": [
        {
            "logic": "OR",
            "segments": [
                {
                    "segment": "appAffinity",
                    "params": {"app": "https://example.test/affinity/id/app/youtube", "minScore": 0.8},
                },
                {
                    "segment": "genreAffinity",
                    "params": {"genre": "https://example.test/affinity/id/genre/sports", "minScore": 0.5},
                },
            ],
        }
    ],
}


def _above(item: dict[str, Any], kind: str, target: str, threshold: str) -> bool:
    score = item["scores"].get(kind, {}).get(target)
    return score is not None and Decimal(score) > Decimal(threshold)


def _q2(item: dict[str, Any]) -> bool:
    either = _above(item, "app", "youtube", "0.8") or _above(item, "genre", "sports", "0.5")
    return either and not _above(item, "genre", "news", "0.5")


def _evaluate(env: dict[str, str], request: dict[str, Any]) -> dict[str, Any]:
    status, answer = _send("POST", EVALUATE_ROUTE, request, env)
    assert (status, answer.get("status")) == (200, "ok"), answer
    return answer


def test_the_notes_q2_call_counts_15(demo_env: dict[str, str]) -> None:  # noqa: F811
    expected = sum(1 for item in DATA.values() if _q2(item))
    assert expected == 15
    assert _evaluate(demo_env, Q2_WIRE)["value"] == expected


def test_the_notes_q2_call_by_dma(demo_env: dict[str, str]) -> None:  # noqa: F811
    answer = _evaluate(demo_env, {**Q2_WIRE, "groupBy": [{"field": "households.dma"}]})
    groups = {group["key"]: group["value"] for group in answer["groups"]}
    assert groups == {"Hill Country": 4, "Lakeside": 5, "Metro East": 3, "Metro West": 3}


def test_the_notes_q2_call_as_a_members_read(demo_env: dict[str, str]) -> None:  # noqa: F811
    request = {key: value for key, value in Q2_WIRE.items() if key != "metrics"}
    answer = _evaluate(demo_env, {**request, "read": "members", "maxMembers": 40})
    expected = sorted(f"{ID}hh/{hh}" for hh, item in DATA.items() if _q2(item))
    assert sorted(member["value"] for member in answer["members"]) == expected


def test_the_sql_sides_cross_check_call_counts_18(demo_env: dict[str, str]) -> None:  # noqa: F811
    call = copy.deepcopy(Q2_WIRE)
    call["segmentLogic"] = "OR"
    call["segments"] = [call["segmentGroups"][0]["segments"][1]]  # sports > 0.5
    call["segmentGroups"] = [
        {
            "logic": "AND",
            "segments": [
                {"segment": "appAffinity", "params": {"app": f"{ID}app/youtube", "minScore": 0.8}},
                {
                    "segment": "appAffinity",
                    "params": {"app": f"{ID}app/youtube_tv", "minScore": 0.8},
                    "polarity": "exclude",
                },
            ],
        }
    ]
    assert _evaluate(demo_env, call)["value"] == 18


@pytest.mark.parametrize("compile_only", [False, True])
@pytest.mark.parametrize("revision", [1, 1.0, None, 999999])
def test_group_segment_revision_pins(
    demo_env: dict[str, str],  # noqa: F811
    compile_only: bool,
    revision: int | float | None,
) -> None:
    call = copy.deepcopy(Q2_WIRE)
    call["segmentGroups"][0]["segments"][1]["expectedRevision"] = revision
    route = EVALUATE_ROUTE + "/compile" if compile_only else EVALUATE_ROUTE
    status, answer = _send("POST", route, call, demo_env)
    assert status == 200, answer
    if revision in (None, 1):
        assert answer["status"] == "ok", answer
    else:
        assert (answer["status"], answer.get("code")) == ("refused", "revision_mismatch")
        assert "query" not in answer
        if not compile_only:
            assert answer["answerExecutions"] == 0


@pytest.mark.parametrize("outer,inner", [("AND", "OR"), ("OR", "AND")])
@pytest.mark.parametrize("read", ["count", "members"])
@pytest.mark.parametrize("explicit_empty", [False, True])
def test_group_only_reads_match_the_data(
    demo_env: dict[str, str],  # noqa: F811
    outer: str,
    inner: str,
    read: str,
    explicit_empty: bool,
) -> None:
    eligible = [{f"{ID}hh/{hh}" for hh, item in DATA.items() if _above(item, *condition)} for condition in GROUP_ONLY]
    first, second, third, fourth = eligible
    expected = (first | second) & (third | fourth) if outer == "AND" else (first & second) | (third & fourth)
    assert expected
    conditions = [_condition(*condition) for condition in GROUP_ONLY]
    call = {
        "entity": "household",
        "read": read,
        "segmentLogic": outer,
        "segmentGroups": [{"logic": inner, "segments": contents} for contents in (conditions[:2], conditions[2:])],
    }
    if explicit_empty:
        call["segments"] = []
    if read == "members":
        call["maxMembers"] = 40
    answer = _evaluate(demo_env, call)
    assert answer["answerExecutions"] == 1
    if read == "count":
        assert answer["value"] == len(expected)
    else:
        assert sorted(member["value"] for member in answer["members"]) == sorted(expected)
