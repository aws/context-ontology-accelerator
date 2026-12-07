# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Concurrent requests in one process answer correctly, and leave the process able to answer.

RDFLib's SPARQL parser shares one pyparsing grammar per process, and two threads parsing at once can corrupt it for
the life of the process, cold or warm. The local API serves each request on its own thread, so every guard parse in
the engine must be serialised. Each run is a fresh interpreter, since a corrupted grammar never recovers.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from coa_metric_graph.measure_operation import real_measure_operation
from coa_metric_graph.runtime import real_query_operation
from coa_metric_graph.sparql_parsing import PARSE_LOCK

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[4]
PACKAGE = Path(__file__).resolve().parents[2]

SCRIPT = """
import collections, json, sys, threading
from pathlib import Path
sys.path[:0] = sys.argv[1:3]
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.query_firewall import parsed
prototype = Path(sys.argv[3])
files = tuple(prototype / name for name in ("segments.yaml", "sources.json", "measures.json"))
request = {
    "segments": [
        {"segment": "appAffinity", "params": {"app": "https://example.test/affinity/id/app/youtube", "minScore": 0.8}}
    ],
    "metrics": ["member_count"],
}
outcomes, crashes = [], []
threading.excepthook = lambda args: crashes.append(type(args.exc_value).__name__)
def call(barrier):
    barrier.wait()
    result = execute_measure(*files, request)
    outcomes.append(f"{result.get('status')}:{result.get('code')}")
def guard(barrier):
    barrier.wait()
    for _ in range(10):
        try:
            parsed("SELECT ?s WHERE { GRAPH <https://e.test/g> { ?s <https://e.test/p> ?o FILTER(?o > 1) } }")
            outcomes.append("guard:ok")
        except Exception as error:
            outcomes.append(f"guard:{type(error).__name__}")
rounds = []
for _ in range(2):
    barrier = threading.Barrier(8)
    threads = [threading.Thread(target=call, args=(barrier,)) for _ in range(4)]
    threads += [threading.Thread(target=guard, args=(barrier,)) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    rounds.append(dict(collections.Counter(outcomes)))
    outcomes.clear()
after = execute_measure(*files, request)
print(json.dumps({"rounds": rounds, "crashes": crashes, "after": [after.get("status"), after.get("code")]}))
"""


REGISTRATION_SCRIPT = """
import collections, json, sys, tempfile, threading
from pathlib import Path
sys.path[:0] = sys.argv[1:4]
from measure_support import write_fixture
from coa_metric_graph.measure_runtime import register_measures
from coa_metric_graph.query_firewall import parsed
fixture = write_fixture(Path(tempfile.mkdtemp()))
outcomes, crashes = [], []
threading.excepthook = lambda args: crashes.append(type(args.exc_value).__name__)
def register(barrier):
    barrier.wait()
    for _ in range(5):
        try:
            outcomes.append(f"register:{len(register_measures(*fixture).warnings)}")
        except Exception as error:
            outcomes.append(f"register:{type(error).__name__}")
def guard(barrier):
    barrier.wait()
    for _ in range(10):
        try:
            parsed("SELECT ?s WHERE { GRAPH <https://e.test/g> { ?s <https://e.test/p> ?o FILTER(?o > 1) } }")
            outcomes.append("guard:ok")
        except Exception as error:
            outcomes.append(f"guard:{type(error).__name__}")
barrier = threading.Barrier(8)
threads = [threading.Thread(target=register, args=(barrier,)) for _ in range(4)]
threads += [threading.Thread(target=guard, args=(barrier,)) for _ in range(4)]
[t.start() for t in threads]
[t.join() for t in threads]
print(json.dumps({"outcomes": dict(collections.Counter(outcomes)), "crashes": crashes}))
"""

TRIG = '<https://e.test/g> { <https://e.test/s> <https://e.test/p> "2"^^<http://www.w3.org/2001/XMLSchema#integer> . }'
SELECT = "SELECT ?s WHERE { GRAPH <https://e.test/g> { ?s <https://e.test/p> ?o FILTER(?o > 1) } }"


def _run(script: str = SCRIPT, *paths: Path) -> dict[str, object]:
    paths = paths or (PACKAGE / "src", ROOT / "libs" / "common" / "src", PACKAGE / "tests/fixtures/affinity/prototype")
    done = subprocess.run(
        [sys.executable, "-I", "-B", "-W", "ignore", "-c", script, *map(str, paths)],
        capture_output=True,
        text=True,
        timeout=300,
        check=True,
    )
    result: dict[str, object] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


@pytest.mark.parametrize("attempt", range(2))
def test_concurrent_first_requests_all_answer_and_the_process_keeps_answering(attempt: int) -> None:
    result = _run()
    assert result["crashes"] == []
    assert result["rounds"] == [{"ok:None": 4, "guard:ok": 40}] * 2
    assert result["after"] == ["ok", None]


@pytest.mark.parametrize("operation", [real_query_operation, real_measure_operation])
def test_a_local_evaluation_parses_its_query_under_the_process_parse_lock(
    tmp_path: Path, operation: Callable[[str, str], object]
) -> None:
    dataset = tmp_path / "graph.trig"
    dataset.write_text(TRIG)
    results: list[object] = []
    with PARSE_LOCK:
        worker = threading.Thread(target=lambda: results.append(operation(str(dataset), SELECT)))
        worker.start()
        worker.join(timeout=1.0)
        assert worker.is_alive(), "the query was parsed while another thread held the parse lock"
    worker.join(timeout=30)
    assert [str(cell.value) for row in results[0].rows for cell in row] == ["https://e.test/s"]


def test_concurrent_registrations_and_guard_parses_all_answer() -> None:
    result = _run(REGISTRATION_SCRIPT, PACKAGE / "src", ROOT / "libs" / "common" / "src", PACKAGE / "tests" / "unit")
    assert result["crashes"] == []
    assert result["outcomes"] == {"register:0": 20, "guard:ok": 40}
