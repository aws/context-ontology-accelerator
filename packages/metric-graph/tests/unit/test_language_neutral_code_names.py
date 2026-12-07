# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""On graph, every refusal code the prototype can raise has a language-neutral name.

The codes are read from the source, as the code argument of every AdmissionError-family call and every refuse(...)
call, plus the public codes of pending decisions and the worker's refusal statuses. No name may mention SQL, SPARQL,
RDF, IRI, graph or predicate, except the established invalid-IRI and graph-scope codes.
"""

from __future__ import annotations

import re
from pathlib import Path

from test_refusal_counters import CASES

from coa_metric_graph.measure_models import PUBLIC_CODES
from coa_metric_graph.runtime import CHILD_REFUSAL_STAGES

SOURCE = Path(__file__).resolve().parents[2] / "src" / "coa_metric_graph"
CALLER = r"\b(?:\w*Error|\w*Refusal|PendingDecision|refuse)\("
CALL = re.compile(CALLER + r'\s*(?:"[a-z_]+"\s*,\s*|\w+\s*,\s*)?"([a-z][a-z_]*)"')  # (stage,)? code
FORBIDDEN = re.compile(r"sql|sparql|rdf|iri|graph|predicate")
SEALED = {"invalid_iri", "graph_scope", "predicate_scope"}  # graph-scope vocabulary, before this work


def raised_codes() -> set[str]:
    found = {match.group(1) for path in SOURCE.glob("*.py") for match in CALL.finditer(path.read_text())}
    stages = {"import", "definition", "configuration", "binding", "references", "request_shape", "query_semantics",
              "composition", "guard", "execution"}  # fmt: skip
    return (found - stages) | set(PUBLIC_CODES.values()) | set(CHILD_REFUSAL_STAGES)


def test_the_scan_finds_the_codes_the_refusal_tests_observe() -> None:
    codes = raised_codes()
    assert {case.code for case in CASES.values()} <= codes
    assert {"engine_error", "malformed_result", "time_not_queryable", "fan_out_refused", "row_limit"} <= codes
    assert len(codes) >= 50


def test_every_new_code_name_is_language_neutral() -> None:
    assert sorted(code for code in raised_codes() - SEALED if FORBIDDEN.search(code)) == []


def test_the_established_exceptions_are_still_raised() -> None:
    assert raised_codes() >= SEALED
