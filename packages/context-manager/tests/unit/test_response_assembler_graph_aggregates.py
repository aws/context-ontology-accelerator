# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 aggregate answers render their typed aggregate values.

Graph Tier 1 asks for it with ``graph_aggregate=True``. Its average answers with its avg, and a column the route
types ``average`` splits into ``.avg``, ``.sum`` and ``.count``. Every other EvaluateMetrics answer reads as before:
a SQL structured average, a non-average dict cell, and an empty average.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_serve.response_assembler import ResponseAssembler
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

AVERAGE = {"avg": "0.7725", "sum": "18.54", "count": 24}


def _call(metric: str) -> dict[str, Any]:
    return {"entity": "household", "metrics": [metric]}


def _assemble(metric: str, answer: dict[str, Any], **flag: bool) -> tuple[str | None, Any]:
    result = ResponseAssembler().assemble_evaluated(
        namespace="N1", call=_call(metric), answer={"status": "ok", "answerExecutions": 1, **answer},
        trace=TraceCollector(), **flag,
    )  # fmt: skip
    rows = None if result.result_rows is None else [dict(r) for r in result.result_rows]
    return result.synthesized_answer, rows


def _table(metric: str, datatype: str, cell: Any, extra: tuple[str, Any] | None = None) -> dict[str, Any]:
    columns = [{"name": metric, "role": "measure", "datatype": datatype}]
    row = [cell]
    if extra is not None:
        columns.insert(0, {"name": extra[0], "role": "measure", "datatype": "decimal"})
        row.insert(0, extra[1])
    return {"value": cell, "columns": columns, "rows": [row]}


def test_a_graph_average_answers_with_its_avg_and_splits_its_cell() -> None:
    summary, rows = _assemble("app_affinity_score_avg", _table("app_affinity_score_avg", "average", AVERAGE),
                              graph_aggregate=True)  # fmt: skip
    assert summary == "app_affinity_score_avg: 0.7725"
    assert rows == [{"app_affinity_score_avg.avg": "0.7725", "app_affinity_score_avg.sum": "18.54",
                     "app_affinity_score_avg.count": 24}]  # fmt: skip


def test_any_other_average_answer_reads_as_before() -> None:
    summary, rows = _assemble("order_value_avg", _table("order_value_avg", "average", AVERAGE))
    assert summary == "1 rows."
    assert rows == [{"order_value_avg": AVERAGE}]


def test_a_non_average_dict_cell_is_not_split_even_for_graph() -> None:
    cell = {"lat": "1.5", "lon": "2.5"}
    _, rows = _assemble("geo", _table("geo", "point", cell), graph_aggregate=True)
    assert rows == [{"geo": cell}]


def test_a_split_never_overwrites_another_column() -> None:
    _, rows = _assemble("a", _table("a", "average", AVERAGE, extra=("a.avg", "9.99")), graph_aggregate=True)
    assert rows == [{"a.avg": "9.99", "a": AVERAGE}]


def test_an_empty_graph_average_reads_as_before() -> None:
    empty = {"avg": None, "sum": None, "count": 0}
    summary, _ = _assemble("x_avg", _table("x_avg", "average", empty), graph_aggregate=True)
    assert summary == "1 rows."
