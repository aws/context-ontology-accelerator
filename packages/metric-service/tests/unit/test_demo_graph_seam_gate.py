# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The demo-only graph seam is off unless COA_LOCAL_DEMO is exactly 1 outside a Lambda.

The prototype runtime is a recording fake, so these run in the CI target without the prototype on the path.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from .test_evaluate_metrics_demo_seam import _handle
from .test_evaluate_metrics_graph import SOCCER_FANS_INTO_JAZZ, _demo, declare_member
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]
OFF_FLAGS = ["", "0", "true", "yes", "on", " 1", "1 ", "01", "TRUE"]


def _recording_runtime() -> tuple[SimpleNamespace, list[str]]:
    calls: list[str] = []

    def register(*_: Any) -> None:
        calls.append("register_measures")

    def execute(*_: Any, **__: Any) -> dict[str, Any]:
        calls.append("execute_measure")
        return {"status": "ok", "metric": "member_count", "value": 2, "query": "SELECT 2"}

    return SimpleNamespace(register_measures=register, execute_measure=execute), calls


def _graph_call(tmp_path: Path, env: dict[str, str]) -> tuple[dict[str, Any], list[str], int]:
    declare_member()
    runtime, calls = _recording_runtime()
    manifest = {"COA_DEMO_GRAPH_CATALOG": str(_demo(tmp_path))}
    with patch("coa_metrics.api.graph_source._runtime", return_value=runtime):
        response, answer, executor = _handle(SOCCER_FANS_INTO_JAZZ, manifest | env)
    assert response["statusCode"] == 200
    return answer, calls, len(executor.calls)


@pytest.mark.parametrize("flag", [None, *OFF_FLAGS])
def test_a_graph_source_is_refused_unless_the_flag_is_exactly_1(tmp_path: Path, flag: str | None) -> None:
    env = {} if flag is None else {"COA_LOCAL_DEMO": flag}
    answer, runtime_calls, sql_calls = _graph_call(tmp_path, env)
    assert {k: v for k, v in answer.items() if k != "message"} == {
        "status": "refused",
        "code": "unsupported_kind",
        "answerExecutions": 0,
    }
    assert answer["message"]  # a refusal says why
    assert (runtime_calls, sql_calls) == ([], 0)


@pytest.mark.parametrize("flag", [None, "1", *OFF_FLAGS])
def test_inside_a_lambda_a_graph_source_is_refused_whatever_the_flag(tmp_path: Path, flag: str | None) -> None:
    env = {"AWS_LAMBDA_FUNCTION_NAME": "metric-api"} | ({} if flag is None else {"COA_LOCAL_DEMO": flag})
    answer, runtime_calls, sql_calls = _graph_call(tmp_path, env)
    # In a Lambda the call goes to the registered source; G1 has no status or configuration
    assert (answer["status"], answer["code"], answer["answerExecutions"]) == ("refused", "graph_source_unusable", 0)
    assert answer["message"].startswith("graph source 'G1' ")
    assert (runtime_calls, sql_calls) == ([], 0)


def test_the_exact_flag_outside_a_lambda_runs_the_seam(tmp_path: Path) -> None:
    answer, runtime_calls, sql_calls = _graph_call(tmp_path, {"COA_LOCAL_DEMO": "1"})
    assert (answer["status"], answer["answerExecutions"], sql_calls) == ("ok", 1, 0)
    assert "execute_measure" in runtime_calls
