# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The execution layer's SPARQL firewall refuses independently of the metric guard: with the
measure guard replaced by a no-op, a final query outside graph scope, predicate scope or the read-only form is refused
with 0 submissions; with the firewall replaced by a no-op, the guard still refuses on its own."""

from __future__ import annotations

import multiprocessing
from collections.abc import Callable
from pathlib import Path

import pytest
from measure_support import write_fixture

from coa_metric_graph import measure_runtime
from coa_metric_graph.measure_models import MeasureRows

GRAPH = "<https://example.test/fm/graph>"
PLACED = "<https://example.test/fm/schema/placed>"
AMOUNT = "<https://example.test/fm/schema/amount>"
UNDECLARED = "<https://example.test/fm/schema/undeclared>"  # on no list: sources declare no predicate allowlist
OTHER = "<https://example.test/fm/other>"
EXISTS = f"FILTER EXISTS {{ ?member {PLACED} "
READ = {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"]}


def replaced(old: str, new: str) -> Callable[[str], str]:
    def tamper(query: str) -> str:
        assert old in query
        return query.replace(old, new, 1)

    return tamper


def whole(text: str) -> Callable[[str], str]:
    return lambda query: text


def run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: Callable[[str], str], *, bypass: str = "guard"
) -> tuple[dict[str, object], int]:
    """Execute READ with one layer replaced by a no-op and the rendered text tampered; count real submissions."""
    render = measure_runtime.render_ungrouped
    monkeypatch.setattr(measure_runtime, "render_ungrouped", lambda *args: tamper(render(*args)))
    noop: Callable[..., None] = lambda *args: None  # noqa: E731
    monkeypatch.setattr(measure_runtime, "guard_measure_query" if bypass == "guard" else "check_final_query", noop,
                        raising=bypass == "guard")  # fmt: skip
    calls = multiprocessing.get_context("fork").Value("i", 0)

    def counted(dataset: str, query: str) -> MeasureRows:
        with calls.get_lock():
            calls.value += 1
        return measure_runtime.real_measure_operation(dataset, query)

    result = measure_runtime.execute_measure(*write_fixture(tmp_path), READ, operation=counted)
    return result, calls.value


SCOPE_BREAKS = {
    "another_graph": (replaced(f"GRAPH {GRAPH}", f"GRAPH {OTHER}"), "graph_scope"),
    "variable_graph": (replaced(f"GRAPH {GRAPH}", "GRAPH ?g"), "graph_scope"),
    "from_clause": (replaced(" WHERE {", f" FROM {OTHER} WHERE {{"), "graph_scope"),
    "from_named_clause": (replaced(" WHERE {", f" FROM NAMED {OTHER} WHERE {{"), "graph_scope"),
    "default_graph_triple": (replaced(" WHERE {\n", f" WHERE {{\n  ?member {PLACED} ?outside .\n"), "graph_scope"),
    "service": (replaced(EXISTS, f"SERVICE <https://elsewhere.test/sparql> {{ ?member ?p ?o }}\n    {EXISTS}"),
                "graph_scope"),
    "variable_predicate": (replaced(f"?f {AMOUNT} ?v", "?f ?anything ?v"), "predicate_scope"),
    "variable_predicate_in_exists": (replaced(EXISTS, "FILTER EXISTS { ?member ?anything "), "predicate_scope"),
    "property_path": (replaced(f"?f {AMOUNT} ?v", f"?f {AMOUNT}|{UNDECLARED} ?v"), "predicate_scope"),
    "construct": (whole(f"CONSTRUCT {{ ?f {AMOUNT} ?v }} WHERE {{ GRAPH {GRAPH} {{ ?f {AMOUNT} ?v }} }}"),
                  "unsupported_query"),
    "ask": (whole(f"ASK {{ GRAPH {GRAPH} {{ ?f {AMOUNT} ?v }} }}"), "unsupported_query"),
    "describe": (whole(f"DESCRIBE ?f WHERE {{ GRAPH {GRAPH} {{ ?f {AMOUNT} ?v }} }}"), "unsupported_query"),
    "insert": (whole(f"INSERT DATA {{ GRAPH {GRAPH} {{ <urn:a> {AMOUNT} 1 }} }}"), "unsupported_query"),
    "delete_where": (whole(f"DELETE WHERE {{ GRAPH {GRAPH} {{ ?f {AMOUNT} ?v }} }}"), "unsupported_query"),
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(SCOPE_BREAKS))
def test_the_firewall_refuses_with_the_metric_guard_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    tamper, code = SCOPE_BREAKS[name]
    result, submissions = run(tmp_path, monkeypatch, tamper)
    assert (result["status"], result.get("stage"), result.get("code"), submissions) == ("refused", "guard", code, 0)


def test_control_the_compiled_query_passes_the_firewall_with_the_guard_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, submissions = run(tmp_path, monkeypatch, lambda query: query)
    assert (result["status"], result["value"], submissions) == ("ok", "200.00", 1)


@pytest.mark.parametrize("name", ["another_graph", "variable_predicate", "insert"])
def test_the_metric_guard_refuses_with_the_firewall_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    result, submissions = run(tmp_path, monkeypatch, SCOPE_BREAKS[name][0], bypass="firewall")
    assert (result["status"], submissions) == ("refused", 0)


def test_a_constant_predicate_the_source_never_listed_passes_the_firewall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no predicate allowlist: a constant IRI predicate inside the source's graph is sent."""
    result, submissions = run(tmp_path, monkeypatch, replaced(f"?f {AMOUNT} ?v", f"?f {UNDECLARED} ?v"))
    assert (result["status"], submissions) == ("ok", 1), result
