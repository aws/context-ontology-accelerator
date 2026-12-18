# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A graph EvaluateMetrics/CompileMetrics call logs one ``graph_evaluate_timing`` line saying where its time went.

The deployed log group showed only REPORT and error lines, so a slow graph answer could not be placed. One INFO
line per call now gives each part in milliseconds: authorize, catalog load, source, the engine (and in it the Neptune
calls, summed and counted), decode, and the whole.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import graph_source, graph_timing

from .registered_graph_source import SOURCE_ID, _documents, _row, _send
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_graph_source_usable import LAMBDA, REQUEST

pytestmark = pytest.mark.unit

SELECT_S = 0.03
ROUTE = "/namespaces/{namespaceId}/evaluate-metrics"
IMPORT_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"


class _Lines:
    """Stands in for the module's logger and keeps what it was told."""

    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, Any]]] = []

    def info(self, event: str, **fields: Any) -> None:
        self.records.append((event, fields))

    def timings(self) -> list[dict[str, Any]]:
        return [f for e, f in self.records if e == graph_timing.EVENT]


class _Engine:
    """A graph source's executor: each ``select`` takes a moment, as a Neptune call does."""

    row_cap = 100

    def __init__(self) -> None:
        self.calls = 0

    def select(self, query: object, timeout_seconds: float) -> bytes:
        self.calls += 1
        time.sleep(SELECT_S)
        return b"{}"


def _entry_point(selects: int) -> ModuleType:
    """The deployed entry point stand-in: ``selects`` executor calls, then a members answer; compile sends none."""
    module = ModuleType("coa_metric_graph.deployed")

    def evaluate_graph(*paths: Path, executor: Any = None, **kwargs: Any) -> dict[str, Any]:
        for _ in range(selects):
            executor.select(object(), 1.0)
        return {"status": "ok", "members": [], "query": "SELECT ?member {}"}

    def compile_graph(*paths: Path, **kwargs: Any) -> dict[str, Any]:
        return {"status": "ok", "query": "SELECT ?member {}"}

    module.evaluate_graph = evaluate_graph  # type: ignore[attr-defined]
    module.compile_graph = compile_graph  # type: ignore[attr-defined]
    return module


def _call(route: str, selects: int = 2) -> tuple[int, Any, _Lines, _Engine]:
    lines, engine = _Lines(), _Engine()
    row = _row()
    status, answer = _send(
        IMPORT_ROUTE,
        {"dataSourceId": SOURCE_ID, "documents": _documents(), "loss": []},
        row,
    )
    assert status == 200, answer
    with (
        patch.dict("sys.modules", {"coa_metric_graph.deployed": _entry_point(selects)}),
        patch.object(graph_timing, "logger", lines),
        patch.object(graph_source, "_executor", return_value=engine),
    ):
        status, answer = _send(route, REQUEST, row, LAMBDA)
    return status, answer, lines, engine


@pytest.mark.usefixtures("neptune")
def test_a_graph_evaluate_logs_one_line_with_each_part_and_the_neptune_calls() -> None:
    status, answer, lines, engine = _call(ROUTE)
    assert (status, answer["status"]) == (200, "ok"), answer
    (line,) = lines.timings()
    assert engine.calls == 2 and line["neptune_calls"] == 2
    assert line["neptune_ms"] >= 2 * SELECT_S * 1000 * 0.8
    assert line["engine_ms"] >= line["neptune_ms"] and line["compile_guard_ms"] >= 0
    for part in ("authorize_ms", "catalog_load_ms", "source_ms", "decode_ms"):
        assert line[part] >= 0, part
    assert line["catalog_load_ms"] > 0 and line["source_ms"] > 0
    assert line["total_ms"] >= line["engine_ms"] + line["catalog_load_ms"]
    assert (line["surface"], line["namespace"], line["status"]) == ("EvaluateMetrics", "N1", 200)


@pytest.mark.usefixtures("neptune")
def test_the_line_names_no_query_segment_or_member() -> None:
    _, _, lines, _ = _call(ROUTE)
    (line,) = lines.timings()
    text = json.dumps(line)
    assert "SELECT" not in text and "appAffinity" not in text and REQUEST["segments"][0]["params"]["app"] not in text


@pytest.mark.usefixtures("neptune")
def test_a_compile_logs_its_line_with_no_neptune_call() -> None:
    status, answer, lines, engine = _call(ROUTE + "/compile")
    assert status == 200 and answer["status"] == "ok", answer
    (line,) = lines.timings()
    assert line["surface"] == "CompileMetrics" and line["neptune_calls"] == 0 and line["neptune_ms"] == 0
    assert engine.calls == 0 and line["engine_ms"] >= 0


@pytest.mark.usefixtures("neptune")
def test_a_graph_call_refused_before_the_engine_still_logs_exactly_one_line() -> None:
    # The source is unusable (no named graph): refused before compiling, no engine call, but the graph call is timed.
    lines = _Lines()
    row = _row(dataNamedGraph=None)
    status, _ = _send(
        IMPORT_ROUTE,
        {"dataSourceId": SOURCE_ID, "documents": _documents(), "loss": []},
        row,
    )
    assert status == 200
    with (
        patch.dict("sys.modules", {"coa_metric_graph.deployed": _entry_point(1)}),
        patch.object(graph_timing, "logger", lines),
    ):
        status, answer = _send(ROUTE, REQUEST, row, LAMBDA)
    assert answer["code"] == "graph_source_unusable"
    (line,) = lines.timings()
    assert line["neptune_calls"] == 0 and line["engine_ms"] == 0 and line["total_ms"] >= line["catalog_load_ms"] > 0


@pytest.mark.usefixtures("neptune")
def test_a_graph_call_refused_by_its_shape_logs_exactly_one_line() -> None:
    lines = _Lines()
    row = _row()
    status, _ = _send(
        IMPORT_ROUTE,
        {"dataSourceId": SOURCE_ID, "documents": _documents(), "loss": []},
        row,
    )
    assert status == 200
    bad = {**REQUEST, "timeoutMs": 1000}  # a compile declares no timeoutMs: the shape step refuses it early
    with (
        patch.dict("sys.modules", {"coa_metric_graph.deployed": _entry_point(1)}),
        patch.object(graph_timing, "logger", lines),
    ):
        status, answer = _send(ROUTE + "/compile", bad, row, LAMBDA)
    assert answer["status"] == "refused" and answer["code"] == "undeclared_field", answer
    (line,) = lines.timings()
    assert line["surface"] == "CompileMetrics" and line["engine_ms"] == 0 and line["neptune_calls"] == 0


@pytest.mark.usefixtures("neptune")
def test_a_call_that_is_not_a_graph_call_logs_nothing() -> None:
    lines = _Lines()
    row = _row()
    with patch.object(graph_timing, "logger", lines):
        status, answer = _send(ROUTE, {**REQUEST, "entity": "no-such-entity"}, row, LAMBDA)
    assert lines.records == [], answer


def test_a_logger_that_fails_never_replaces_the_response() -> None:
    class _Broken:
        def info(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("the log sink is down")

    opened = graph_timing.begin("EvaluateMetrics", "N1")
    graph_timing.mark_graph()
    with patch.object(graph_timing, "logger", _Broken()), pytest.warns(UserWarning, match="not logged"):
        graph_timing.finish(opened, 200)


def test_neptune_calls_are_counted_exactly_from_several_threads() -> None:
    from concurrent.futures import ThreadPoolExecutor

    opened = graph_timing.begin("EvaluateMetrics", "N1")
    try:
        engine = graph_timing.timed_engine(type("E", (), {"select": lambda self, q, t: b""})())
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _: engine.select(None, 1.0), range(800)))
        assert opened[0].neptune_calls == 800
    finally:
        graph_timing.finish(opened, None)


def test_the_helpers_do_nothing_outside_a_call() -> None:
    engine = _Engine()
    assert graph_timing.timed_engine(engine) is engine
    with graph_timing.phase("engine"):
        pass
    graph_timing.mark_graph()


def test_a_call_that_took_no_graph_route_logs_nothing() -> None:
    lines = _Lines()
    opened = graph_timing.begin("EvaluateMetrics", "N1")
    with patch.object(graph_timing, "logger", lines):
        graph_timing.finish(opened, 200)
    assert lines.records == []


def test_the_line_reaches_stdout_at_info_when_the_lambda_handler_is_loaded() -> None:
    """The handler module configures structlog at ``LOG_LEVEL`` (default INFO): the line is not filtered out."""
    code = (
        "from coa_metrics.api import graph_timing, metric_api_handler\n"
        "o = graph_timing.begin('EvaluateMetrics', 'N1'); graph_timing.mark_graph(); graph_timing.finish(o, 200)\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "LOG_LEVEL"} | {"PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    emitted = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    (line,) = [r for r in emitted if r.get("event") == graph_timing.EVENT]
    assert line["level"] == "info" and line["total_ms"] >= 0
