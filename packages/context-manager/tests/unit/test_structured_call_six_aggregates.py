# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On SQL, all six aggregates are reachable from the structured call.

Given a structured call {entity, segments, metrics: [m]} naming a registered metric whose aggregation is COUNT
(facts), COUNT_DISTINCT, SUM, AVG, MIN or MAX, the call goes through the structured-call entrypoint
(evaluate_metrics). The metric reaches the compiler, and its aggregate is in the captured final query, on
PostgreSQL and on Trino. An unknown metric refuses unknown_metric, and a segment named where a metric is required
refuses wrong_kind, each with 0 answer executions. SUM and AVG compile to the same cells, so each metric's answer
is also decoded from one engine row carrying every cell: only the metric's own aggregate gives its value. The
reference cases per aggregate (AVG and COUNT among them) are the end-to-end
witness. The SPARQL half is the graph prototype's.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_serve.tier1.measure_decode import AvgValue
from coa_serve.tier1.metric_evaluate import evaluate_metrics
from coa_serve.tier1.metric_types import MeasureAgg, RefusalReason

from .test_metric_evaluate import _firewall, _jazz_request
from .test_metric_read_dialects import _trino
from .test_metric_read_sql import CATALOG

pytestmark = pytest.mark.unit

# metric -> the aggregate its compiled statement must carry (COUNT facts is COUNT(DISTINCT <fact key>))
_SIX = {
    "order_count": "COUNT(DISTINCT f.order_id) AS fact_count",
    "product_count": "COUNT(DISTINCT f.product) AS distinct_count",
    "sum_amount": "SUM(f.amount) AS sum_value",
    "avg_amount": "SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count",
    "min_amount": "MIN(f.amount) AS min_value",
    "max_amount": "MAX(f.amount) AS max_value",
}


# One engine row with every cell any aggregate reads, each with a distinct value.
_CELLS = {
    "sum_value": Decimal("180.00"),
    "value_count": 3,
    "row_count": 4,
    "fact_count": 4,
    "distinct_count": 2,
    "min_value": Decimal("20.00"),
    "max_value": Decimal("100.00"),
}
# metric -> (its compiled aggregate, the answer decoded from _CELLS)
_ANSWERS = {
    "order_count": (MeasureAgg.COUNT, 4),
    "product_count": (MeasureAgg.COUNT_DISTINCT, 2),
    "sum_amount": (MeasureAgg.SUM, Decimal("180.00")),
    "avg_amount": (MeasureAgg.AVG, AvgValue(Decimal("60.00"), Decimal("180.00"), 3)),
    "min_amount": (MeasureAgg.MIN, Decimal("20.00")),
    "max_amount": (MeasureAgg.MAX, Decimal("100.00")),
}


class _Recorder:
    def __init__(self, rows: list[dict[str, object]] | None = None) -> None:
        self.statements: list[str] = []
        self.rows = rows or []

    async def __call__(self, sql: str) -> list[dict[str, object]]:
        self.statements.append(sql)
        return self.rows


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
@pytest.mark.parametrize(("metric", "aggregate"), _SIX.items(), ids=_SIX.keys())
async def test_each_aggregate_reaches_the_compiler_from_the_structured_call(
    metric: str, aggregate: str, dialect: str
) -> None:
    catalog = CATALOG if dialect == "POSTGRESQL" else _trino(CATALOG)
    executed = _Recorder()
    result = await evaluate_metrics(_jazz_request(metrics=[metric]), catalog, executed, guard=_firewall)
    assert len(executed.statements) == 1 and result.answer_executions == 1, result.refusal
    assert aggregate in executed.statements[0], executed.statements[0]
    assert ("CAST(" in executed.statements[0]) == (dialect == "TRINO"), executed.statements[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
@pytest.mark.parametrize("metric", _ANSWERS)
async def test_each_metric_compiles_and_answers_its_own_aggregate(metric: str, dialect: str) -> None:
    catalog = CATALOG if dialect == "POSTGRESQL" else _trino(CATALOG)
    agg, value = _ANSWERS[metric]
    # COUNT(facts) reads fact_count, never row_count (COUNT(*)), so its row carries a different row_count.
    cells = _CELLS | {"row_count": 9} if metric == "order_count" else _CELLS
    result = await evaluate_metrics(_jazz_request(metrics=[metric]), catalog, _Recorder([cells]), guard=_firewall)
    assert result.refusal is None and result.answer is not None, result.refusal
    assert result.compiled is not None and (result.compiled.agg, result.compiled.dialect) == (agg, dialect)
    assert result.answer.value == value


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
@pytest.mark.parametrize(
    ("metric", "code"),
    [("no_such_metric", RefusalReason.UNKNOWN_METRIC), ("interested_in", RefusalReason.WRONG_KIND)],
    ids=["unknown_metric", "segment_as_metric"],
)
async def test_an_unknown_metric_or_a_segment_as_metric_is_refused_with_no_execution(
    metric: str, code: RefusalReason, dialect: str
) -> None:
    catalog = CATALOG if dialect == "POSTGRESQL" else _trino(CATALOG)
    executed = _Recorder()
    result = await evaluate_metrics(_jazz_request(metrics=[metric]), catalog, executed, guard=_firewall)
    assert result.refusal is not None and result.refusal.reason is code, result.refusal
    assert result.answer_executions == 0 and executed.statements == []
