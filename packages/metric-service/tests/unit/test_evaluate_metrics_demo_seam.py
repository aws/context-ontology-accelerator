# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The demo seam is enabled only explicitly and fails typed; its group keys and values are JavaScript-safe."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_graph import SOCCER_MOMS_INTO_JAZZ, _demo, declare_member
from .test_evaluate_metrics_handler import CALL, CELLS, PG_ITEM, ROUTE, _Executor, _governed, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]
GRAPH_ITEM = {"sourceId": "G1", "sourceSubType": "RDF_SPARQL"}
ANSWERING_RUNTIME = SimpleNamespace(
    register_measures=lambda *_: None,
    execute_measure=lambda *_, **__: {"status": "ok", "metric": "member_count", "value": 2, "query": "SELECT 2"},
)
"""Stands in for the prototype, so the gate tests run without it: if the seam ran, the call would answer ok."""


def _handle(body: dict[str, Any], env: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any], _Executor]:
    from coa_metrics.api import evaluate_metrics

    executor = _Executor([CELLS])
    sources = _Sources({"S1": PG_ITEM, "G1": GRAPH_ITEM})
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(body)}
    with (
        patch.dict("os.environ", env, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=sources),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        for key in ("COA_LOCAL_DEMO", "AWS_LAMBDA_FUNCTION_NAME"):
            if key not in env:
                os.environ.pop(key, None)
        response = evaluate_metrics.handler(event, None)
    return response, json.loads(response["body"]), executor


def test_the_manifest_alone_does_not_enable_the_seam(tmp_path: Path) -> None:
    declare_member()
    with patch("coa_metrics.api.graph_source._runtime", return_value=ANSWERING_RUNTIME):
        _, answer, _ = _handle(SOCCER_MOMS_INTO_JAZZ, {"COA_DEMO_GRAPH_CATALOG": str(_demo(tmp_path))})
    assert (answer["status"], answer.get("code")) == ("refused", "unsupported_kind")


def test_the_demo_seam_never_runs_inside_a_lambda(tmp_path: Path) -> None:
    declare_member()
    env = {
        "COA_DEMO_GRAPH_CATALOG": str(_demo(tmp_path)),
        "COA_LOCAL_DEMO": "1",
        "AWS_LAMBDA_FUNCTION_NAME": "metric-api",
    }
    with patch("coa_metrics.api.graph_source._runtime", return_value=ANSWERING_RUNTIME):
        _, answer, _ = _handle(SOCCER_MOMS_INTO_JAZZ, env)
    # In a Lambda the call goes to the registered source, and G1 (no status, no configuration) is unusable
    assert (answer["status"], answer.get("code")) == ("refused", "graph_source_unusable")


def test_a_missing_manifest_is_503_for_graph_sources_only(tmp_path: Path) -> None:
    env = {"COA_DEMO_GRAPH_CATALOG": str(tmp_path / "missing.json"), "COA_LOCAL_DEMO": "1"}
    _governed()
    sql, answer, _ = _handle(CALL, env)
    assert (sql["statusCode"], answer["status"]) == (200, "ok")
    declare_member()
    graph, body, _ = _handle(SOCCER_MOMS_INTO_JAZZ, env)
    assert graph["statusCode"] == 503 and "missing.json" not in body["message"]


def test_a_prototype_failure_is_503(tmp_path: Path) -> None:
    def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("rdflib child died at /tmp/secret.trig")

    runtime = SimpleNamespace(register_measures=broken, execute_measure=broken)
    declare_member()
    env = {"COA_DEMO_GRAPH_CATALOG": str(_demo(tmp_path)), "COA_LOCAL_DEMO": "1"}
    with patch("coa_metrics.api.graph_source._runtime", return_value=runtime):
        response, body, _ = _handle(SOCCER_MOMS_INTO_JAZZ, env)
    assert response["statusCode"] == 503 and "secret" not in body["message"]


def test_integer_group_keys_beyond_javascript_precision_are_strings() -> None:
    from coa_metrics.api.evaluate_metrics import _exact_numbers

    big = 2**53 + 1
    answer = {
        "status": "ok",
        "groups": [{"key": big, "value": "1"}, {"key": [big, "x"], "value": 2}, {"key": 7, "value": 3}],
    }
    assert _exact_numbers(answer)["groups"] == [
        {"key": str(big), "value": "1"},
        {"key": [str(big), "x"], "value": 2},
        {"key": 7, "value": 3},
    ]
