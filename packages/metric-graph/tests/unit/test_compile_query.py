# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""compile_query: the SPARQL execute_measure submits for a request, returned without running it.

Parity with execute_measure is the contract: the same query for an answered request, the same refusal for one
refused before execution, and the final-query firewall applied as on every execution. deployed.compile_graph is
the deployed route's entry point, which never reaches Neptune.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import ID, JAZZ, interest, write_fixture

from coa_metric_graph import deployed, measure_runtime, neptune_executor
from coa_metric_graph.measure_runtime import compile_query, execute_measure
from coa_metric_graph.models import AdmissionError

SOCCER = interest(ID + "soccer")
JAZZ_075 = {"segment": "interested_in", "params": {"topic": JAZZ, "threshold": 0.75}}
COUNT = {"segments": [SOCCER, JAZZ_075], "segmentLogic": "OR", "metrics": ["member_count"]}
MEMBERS = {"segments": [SOCCER, JAZZ_075], "segmentLogic": "OR", "read": "members", "maxMembers": 10}

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("request_", [COUNT, MEMBERS], ids=["count", "members"])
def test_compile_query_returns_the_query_execute_measure_runs(tmp_path: Path, request_: dict[str, object]) -> None:
    paths = write_fixture(tmp_path)
    compiled = compile_query(*paths, request_)
    answered = execute_measure(*paths, request_)
    assert answered["status"] == "ok"
    assert compiled == {"status": "ok", "profile": compiled["profile"], "query": answered["query"]}


def test_compile_query_refuses_as_execute_measure_does(tmp_path: Path) -> None:
    paths = write_fixture(tmp_path)
    unknown = {**COUNT, "segments": [{"segment": "no_such_segment"}]}
    compiled, answered = compile_query(*paths, unknown), execute_measure(*paths, unknown)
    assert compiled["status"] == "refused" and compiled["code"] == answered["code"]
    assert "query" not in compiled


def test_compile_query_applies_the_final_query_firewall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(query: str, source: object) -> None:
        raise AdmissionError("guard", "graph_scope", "A final query names its own dataset")

    monkeypatch.setattr(measure_runtime, "check_final_query", refuse)
    compiled = compile_query(*write_fixture(tmp_path), COUNT)
    assert (compiled["status"], compiled["code"]) == ("refused", "graph_scope")
    assert "query" not in compiled


class _NeverSends:
    row_cap = 100

    def select(self, query: object, timeout_seconds: float) -> bytes:
        raise AssertionError("compile_graph sent a query to the engine")


def test_deployed_compile_graph_never_reaches_neptune(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deployed.NeptuneExecutor, "from_env", staticmethod(lambda: _NeverSends()))
    paths = write_fixture(tmp_path)
    compiled = deployed.compile_graph(*paths, COUNT)
    # the remote engine's form: the same read with its anchor (measure_compiler.anchor_line), checked the same way
    anchored = measure_runtime.compiled_query(*paths, COUNT, anchor=True).query
    assert compiled["status"] == "ok" and compiled["query"] == anchored


def test_deployed_compile_graph_needs_the_neptune_configuration_evaluate_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COA_GRAPH_NEPTUNE_ENDPOINT", raising=False)
    monkeypatch.delenv(neptune_executor.ENDPOINT_ENV, raising=False)
    with pytest.raises(ValueError):
        deployed.compile_graph(*write_fixture(tmp_path), COUNT)


def test_deployed_compile_graph_refuses_a_query_outside_the_trusted_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = write_fixture(tmp_path)
    real = measure_runtime.compiled_query

    def elsewhere(*args: object, **kwargs: object) -> object:
        compiled = real(*args, **kwargs)
        moved = compiled.source.model_copy(update={"graph": "https://example.test/another-graph"})
        return compiled.model_copy(update={"source": moved})

    monkeypatch.setattr(deployed, "compiled_query", elsewhere)
    compiled = deployed.compile_graph(*paths, COUNT, executor=_NeverSends())
    assert (compiled["status"], compiled["code"]) == ("refused", "graph_scope")
