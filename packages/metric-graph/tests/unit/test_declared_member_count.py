# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A catalog may declare a member count of its own: ``{"aggregate": "MEMBER_COUNT"}``, read as member_count is.

A governed COUNT_DISTINCT of the entity's member identity is one (the console's graph COUNT, saved as a metric), so
it compiles to member_count's query and answers member_count's value, grouped or not. It counts members only: no
fact, value or key.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import MEASURES, PLACED, PRODUCT, interest, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

DECLARED = {"aggregate": "MEMBER_COUNT"}
CALLS = {
    "one-segment": {"segments": [interest()]},
    "by-region": {"segments": [interest()], "groupBy": [{"field": "region"}]},
}


def _answer(tmp_path: Path, metric: str, call: dict[str, object], declared: object = DECLARED) -> dict[str, object]:
    """``metric``'s answer to ``call``; the catalog declares ``customers`` unless it is None (the fixture as it is)."""
    measures = copy.deepcopy(MEASURES)
    if declared is not None:
        measures["measures"]["customers"] = declared  # type: ignore[index]
    return execute_measure(*write_fixture(tmp_path, measures=measures), {**call, "metrics": [metric]})


@pytest.mark.parametrize("name", sorted(CALLS))
def test_a_declared_member_count_answers_as_member_count(tmp_path: Path, name: str) -> None:
    (tmp_path / "builtin").mkdir()
    (tmp_path / "declared").mkdir()
    builtin = _answer(tmp_path / "builtin", "member_count", CALLS[name], None)
    declared = _answer(tmp_path / "declared", "customers", CALLS[name])
    assert builtin["status"] == "ok", builtin
    assert {k: v for k, v in declared.items() if k != "metric"} == {k: v for k, v in builtin.items() if k != "metric"}


@pytest.mark.parametrize("extra", [{"fact": PLACED}, {"key": PRODUCT}, {"value": PRODUCT}])
def test_a_declared_member_count_counts_members_only(tmp_path: Path, extra: dict[str, str]) -> None:
    refused = _answer(tmp_path, "customers", CALLS["one-segment"], {**DECLARED, **extra})
    assert (refused["status"], refused["stage"], refused["code"]) == ("refused", "definition", "bad_definition")
