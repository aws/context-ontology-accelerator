# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""On graph, all six aggregates are reachable from the structured call.

Each registered aggregate (COUNT of facts, COUNT_DISTINCT, SUM, AVG, MIN, MAX) reached through execute_measure with
{segments, metrics: [m]} compiles, its aggregate cell appears in the captured final query, and it answers from exactly
one execution. AVG is answered exactly as SUM / COUNT of the values (two cells, decoded as an exact decimal). An
unknown metric is unknown_metric and a segment named as a metric is wrong_kind, each with 0 executions. Fixture F-M
(measure_support): buyers C1, C2, C3; orders O1 100.00 (P1), O2 50.00, O3 30.00 (P1), O4 20.00, O5 without amount.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import write_fixture

from coa_metric_graph.measure_operation import real_measure_operation
from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}
AGGREGATES = {
    "order_count": ("COUNT(DISTINCT ?f) AS ?facts", 5),
    "product_count": ("COUNT(DISTINCT ?k) AS ?keys", 3),
    "sum_amount": ("SUM(IF(isNumeric(?v), ?v, 0)) AS ?sum", "200.00"),
    "avg_amount": ("COUNT(?v) AS ?n", {"avg": "50.00000000", "sum": "200.00", "count": 4}),
    "min_amount": ("MIN(?v) AS ?min", "20.00"),
    "max_amount": ("MAX(?v) AS ?max", "100.00"),
}


def run(tmp_path: Path, metric: str) -> tuple[dict[str, object], int]:
    log = tmp_path / "executions.log"  # each execution runs in a forked worker: count through a file

    def counted(*args: object, **kwargs: object) -> object:
        with log.open("a") as handle:
            handle.write("x\n")
        return real_measure_operation(*args, **kwargs)  # type: ignore[arg-type]

    request = {"segments": [BUYERS], "metrics": [metric]}
    result = execute_measure(*write_fixture(tmp_path), request, operation=counted)  # type: ignore[arg-type]
    return result, len(log.read_text().splitlines()) if log.exists() else 0


@pytest.mark.parametrize("metric", sorted(AGGREGATES))
def test_each_aggregate_reaches_the_compiler_and_its_final_query(tmp_path: Path, metric: str) -> None:
    cell, value = AGGREGATES[metric]
    result, executions = run(tmp_path, metric)
    assert (result["status"], result.get("metric"), result.get("value"), executions) == ("ok", metric, value, 1)
    assert cell in str(result["query"]), result["query"]
    if metric == "avg_amount":
        assert "SUM(IF(isNumeric(?v), ?v, 0)) AS ?sum" in str(result["query"])


@pytest.mark.parametrize(("metric", "code"), [("nosuch", "unknown_metric"), ("buyers", "wrong_kind")])
def test_an_unknown_metric_or_a_segment_refuses_before_any_execution(tmp_path: Path, metric: str, code: str) -> None:
    result, executions = run(tmp_path, metric)
    assert (result["status"], result.get("code"), executions) == ("refused", code, 0)
