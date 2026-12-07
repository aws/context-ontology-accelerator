# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Concurrent first SPARQL parses in a fresh process must not break the parser.

pyparsing works out each parse action's signature on its first call, by trial
calls that are not thread-safe. Two threads reaching the same action at once in
a fresh process could leave it broken for the life of the process. Each run
below is a new interpreter, so every parse action starts unresolved.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.unit

_RACE = textwrap.dedent(
    """
    import threading

    # Imported BEFORE coa_common.shacl, as serve's query builders are.
    from rdflib.plugins.sparql import prepareQuery

    from coa_common.shacl import safety

    QUERIES = [
        "SELECT $this WHERE { $this <https://e.org/p> ?v . FILTER(?v > 1) }",
        "SELECT ?s WHERE { ?s <https://e.org/p> ?o OPTIONAL { ?o <https://e.org/q> ?w } FILTER(STRLEN(?w) < 3) }",
        "ASK { $this <https://e.org/p>/<https://e.org/q>* ?o . FILTER(REGEX(STR(?o), 'a')) }",
        "CONSTRUCT { ?s <https://e.org/r> ?o } WHERE { ?s <https://e.org/p> ?o . BIND(?o + 1 AS ?n) }",
    ]
    TTL = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix ex: <https://e.org/> .\\n"
        'ex:S a sh:NodeShape ; sh:targetClass ex:C ; sh:sparql [ sh:select '
        '"SELECT $this WHERE { $this ex:p ?v . FILTER(?v > 1 && BOUND(?v)) }" ] .'
    )
    barrier = threading.Barrier(8)
    errors = []

    def screen(i):
        barrier.wait()
        try:
            form = ["SelectQuery", "SelectQuery", "AskQuery", "ConstructQuery"][i % 4]
            safety.screen_query(QUERIES[i % 4], {}, form)
        except Exception as e:
            errors.append(type(e).__name__)

    def load_rule(_i):
        barrier.wait()
        try:
            safety.screen_shapes_turtle(TTL)
        except Exception as e:
            errors.append(type(e).__name__)

    def tier2(i):
        barrier.wait()
        try:
            prepareQuery(QUERIES[i % 4])
        except Exception as e:
            errors.append(type(e).__name__)

    workers = [screen, screen, screen, load_rule, load_rule, tier2, tier2, tier2]
    threads = [threading.Thread(target=f, args=(i,)) for i, f in enumerate(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for i, q in enumerate(QUERIES):
        try:
            prepareQuery(q)
        except Exception as e:
            errors.append("after:" + type(e).__name__)
    print("ERRORS", errors)
    """
)


def test_concurrent_first_parses_in_a_fresh_process_leave_the_parser_working():
    for _ in range(6):
        out = subprocess.run([sys.executable, "-c", _RACE], capture_output=True, text=True, timeout=120, check=True)
        assert "ERRORS []" in out.stdout, out.stdout + out.stderr


def test_engine_guards_cover_the_sparql_grammars():
    from coa_common.shacl.safety import engine_guards_active
    from rdflib.plugins.sparql import parser

    assert engine_guards_active()
    assert parser.Query.__dict__["parse_string"].coa_serialized
    assert parser.UpdateUnit.__dict__["parse_string"].coa_serialized
