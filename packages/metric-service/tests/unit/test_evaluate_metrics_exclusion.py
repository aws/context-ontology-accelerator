# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exclusion (NOT EXISTS) as a per-condition flag, only inside AND and beside a positive condition.

``segments[].polarity`` is ``include`` (the default) or ``exclude``. An excluded condition is allowed only
when the group is AND and at least one condition is positive, and only while ``COA_ALLOW_EXCLUSION`` is on
(the default). Otherwise the call is refused ``unsupported_feature`` with 0 executions before either seam;
an unknown polarity is ``not_in_enum``. The seam gets the Smithy ``polarity: "exclude"`` unchanged;
``include`` is not sent.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from coa_common.refusal_registry import REGISTRY

from .test_evaluate_metrics_graph import SOCCER_MOMS_INTO_JAZZ, declare_member
from .test_evaluate_metrics_handler import CALL, _governed
from .test_evaluate_metrics_segment_logic import _graph, _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


def _call(*polarities: str | None, logic: str | None = None) -> dict[str, Any]:
    segments = [{"segment": "real"} | ({"polarity": p} if p else {}) for p in polarities]
    return {**CALL, "segments": segments} | ({"segmentLogic": logic} if logic else {})


def test_an_excluded_condition_beside_a_positive_one_reaches_the_seam() -> None:
    _governed()
    status, _, _, seen = _sql(_call(None, "exclude"))
    assert status == 200 and len(seen) == 1
    assert [s.get("polarity") for s in seen[0]["segments"]] == [None, "exclude"]


def test_include_is_the_default_and_is_not_sent() -> None:
    _governed()
    _, _, _, seen = _sql(_call("include", "include"))
    assert [s.get("polarity") for s in seen[0]["segments"]] == [None, None]


@pytest.mark.parametrize(
    ("call", "env"),
    [
        (_call("exclude", "exclude"), {}),
        (_call("exclude"), {}),
        (_call(None, "exclude", logic="OR"), {}),
        (_call(None, "exclude"), {"COA_ALLOW_EXCLUSION": "0"}),
        (_call(None, "exclude"), {"COA_ALLOW_EXCLUSION": "no"}),
        (_call(None, "exclude"), {"COA_ALLOW_EXCLUSION": " off"}),
    ],
    ids=["no-positive-condition", "only-exclusion", "inside-or", "flag-off", "flag-no", "flag-spaced-off"],
)
def test_exclusion_outside_its_form_is_unsupported_feature_with_no_execution(
    call: dict[str, Any], env: dict[str, str]
) -> None:
    _governed()
    status, body, executor, seen = _sql(call, env)
    assert (status, body["status"], body["code"], body["answerExecutions"]) == (
        200,
        "refused",
        "unsupported_feature",
        0,
    )
    assert executor.calls == [] and seen == []


def test_an_unknown_polarity_is_not_in_enum() -> None:
    _governed()
    _, body, _, seen = _sql(_call(None, "maybe"))
    assert (body["code"], body["answerExecutions"], seen) == ("not_in_enum", 0, [])


def test_the_graph_route_gets_the_same_rules(tmp_path: Path) -> None:
    declare_member()
    first, second = SOCCER_MOMS_INTO_JAZZ["segments"]
    call = {**SOCCER_MOMS_INTO_JAZZ, "segments": [first, {**second, "polarity": "exclude"}]}
    body, runtime = _graph(tmp_path, call)
    assert body["status"] == "ok" and [s.get("polarity") for s in runtime.requests[0]["segments"]] == [None, "exclude"]
    body, runtime = _graph(tmp_path, {**call, "segmentLogic": "OR"})
    assert (body["code"], body["answerExecutions"], runtime.requests) == ("unsupported_feature", 0, [])


@pytest.mark.parametrize("value", ["off", "0", "no"])
def test_with_the_flag_off_an_explicit_include_is_answered_on_both_routes(tmp_path: Path, value: str) -> None:
    """Include is the default polarity, so the flag refuses only an exclusion."""
    _governed()
    status, body, _, seen = _sql(_call("include", "include"), {"COA_ALLOW_EXCLUSION": value})
    assert (status, body["status"], len(seen)) == (200, "ok", 1)
    declare_member()
    first, second = SOCCER_MOMS_INTO_JAZZ["segments"]
    call = {**SOCCER_MOMS_INTO_JAZZ, "segments": [{**first, "polarity": "include"}, second]}
    body, runtime = _graph(tmp_path, call, {"COA_ALLOW_EXCLUSION": value})
    assert body["status"] == "ok" and len(runtime.requests) == 1


def test_not_in_enum_is_defined_for_enumerated_request_members_too() -> None:
    """One code for an unknown polarity on every layer, and its definition covers it."""
    assert "polarity" in REGISTRY["not_in_enum"]["definition"]
