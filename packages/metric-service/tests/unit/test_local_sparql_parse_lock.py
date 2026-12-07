# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local API's SPARQL store parses under the process-wide parse lock the guards hold.

RDFLib's SPARQL grammar is one pyparsing object per process, and two threads parsing at once can corrupt it for the
life of the process. The local API serves each request on its own thread, so the store's queries and updates must
parse under the same lock as every guard parse, not a lock of their own.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from coa_metric_graph.sparql_parsing import PARSE_LOCK
from coa_metrics.demo_catalog import LocalSparql

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[4]
QUERY = "SELECT ?s WHERE { GRAPH <urn:g> { ?s <urn:p> ?o } }"
UPDATE = "INSERT DATA { GRAPH <urn:g> { <urn:s> <urn:p> 1 } }"

RACE = """
import json, sys, threading
root, sys.path[:0] = sys.argv[1], sys.argv[2:]
import coa_common, coa_metric_graph, coa_metrics, coa_serve
packages = (coa_common, coa_metric_graph, coa_metrics, coa_serve)
outside = [m.__file__ for m in packages if not m.__file__.startswith(root)]
assert not outside, f"imported from outside the checkout: {outside}"
from coa_metrics.demo_catalog import LocalSparql
from coa_metric_graph.sparql_parsing import query_algebra
store = LocalSparql()
store.update("INSERT DATA { GRAPH <urn:g> { <urn:m> <urn:p> 1 . <urn:m> <urn:q> 2 } }")
Q = ("SELECT ?m (COUNT(?x) AS ?c) WHERE { GRAPH <urn:g> { ?m <urn:p> ?x . FILTER(?x != 3) "
     "FILTER EXISTS { ?m <urn:q> ?y } } } GROUP BY ?m")
errors = {"store": 0, "guard": 0}
def store_side():
    for _ in range(40):
        try:
            store.query(Q)
        except Exception:
            errors["store"] += 1
def guard_side():
    for _ in range(40):
        try:
            query_algebra(Q)
        except Exception:
            errors["guard"] += 1
threads = [threading.Thread(target=side) for side in (store_side, guard_side) for _ in range(4)]
[t.start() for t in threads]
[t.join() for t in threads]
after = 0
for _ in range(10):
    try:
        query_algebra(Q)
    except Exception:
        after += 1
print(json.dumps({"errors": errors, "after": after}))
"""


@pytest.mark.parametrize(
    "call", [lambda store: store.query(QUERY), lambda store: store.update(UPDATE)], ids=["query", "update"]
)
def test_the_store_parses_under_the_process_parse_lock(call: Callable[[LocalSparql], object]) -> None:
    store = LocalSparql()
    with PARSE_LOCK:
        worker = threading.Thread(target=call, args=(store,))
        worker.start()
        worker.join(timeout=1.0)
        assert worker.is_alive(), "the store parsed while another thread held the parse lock"
    worker.join(timeout=30)
    assert not worker.is_alive()


def test_the_store_still_answers_with_the_datasets_prefixes() -> None:
    store = LocalSparql()
    store.update("INSERT DATA { GRAPH <urn:g> { <urn:s> rdf:type <urn:C> } }")
    assert store.query("SELECT ?s WHERE { GRAPH <urn:g> { ?s rdf:type <urn:C> } }")["results"]["bindings"] == [
        {"s": {"type": "uri", "value": "urn:s"}}
    ]


@pytest.mark.parametrize("attempt", range(2))
def test_store_queries_beside_guard_parses_leave_the_grammar_whole(attempt: int) -> None:
    # The generated Smithy servers too: evaluate_metrics imports their models, which an installed copy may predate.
    paths = sorted(
        [*ROOT.glob("libs/*/src"), *ROOT.glob("packages/*/src"), *ROOT.glob("smithy-generated/*-python-server")]
    )
    done = subprocess.run(
        [sys.executable, "-I", "-B", "-W", "ignore", "-c", RACE, str(ROOT), *map(str, paths)],
        capture_output=True,
        text=True,
        timeout=300,
        check=True,
    )
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result == {"errors": {"store": 0, "guard": 0}, "after": 0}
