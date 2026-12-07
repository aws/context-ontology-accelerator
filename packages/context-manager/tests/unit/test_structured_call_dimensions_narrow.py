# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On SQL, a metric's dimension list narrows, never widens.

The effective set is every declared dimension reachable many->one from the metric's base dataset, intersected with
its allowedDimensions. Through evaluate_metrics on PostgreSQL and Trino: a groupBy outside allowedDimensions refuses
undeclared_dimension; allowedDimensions naming a field that is not a declared dimension, or one that is not
reachable, does not add it; and a dimension declared after the metric is open to a metric without
allowedDimensions with no change to the metric. Every refusal has 0 answer executions. Admission's half (a metric
naming an undeclared dimension is refused) is the governed store's.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_serve.tier1.metric_evaluate import evaluate_metrics
from coa_serve.tier1.metric_types import MeasureCatalog, RefusalReason

from .test_metric_evaluate import _firewall, _jazz_request
from .test_metric_read_dialects import _trino
from .test_metric_read_sql import CATALOG
from .test_structured_call_six_aggregates import _Recorder

pytestmark = pytest.mark.unit

_DIALECTS = pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])


def _with_allowed(allowed: tuple[str, ...]) -> MeasureCatalog:
    metric = dataclasses.replace(CATALOG.metrics["sum_amount"], allowed_dimensions=allowed)
    return dataclasses.replace(CATALOG, metrics={**CATALOG.metrics, "sum_amount": metric})


def _declaring(dataset: str, column: str, catalog: MeasureCatalog = CATALOG) -> MeasureCatalog:
    ds = catalog.datasets[dataset]
    field = dataclasses.replace(ds.fields[column], dimension=True)
    return dataclasses.replace(
        catalog, datasets={**catalog.datasets, dataset: dataclasses.replace(ds, fields={**ds.fields, column: field})}
    )


async def _group(catalog: MeasureCatalog, dialect: str, group_by: str):
    catalog = catalog if dialect == "POSTGRESQL" else _trino(catalog)
    executed = _Recorder()
    request = _jazz_request(metrics=["sum_amount"], groupBy=[{"field": group_by}])
    result = await evaluate_metrics(request, catalog, executed, guard=_firewall)
    return result, executed.statements


@pytest.mark.asyncio
@_DIALECTS
async def test_a_group_by_outside_allowed_dimensions_refuses_and_inside_answers(dialect: str) -> None:
    narrowed = _with_allowed(("customers.region",))
    outside, statements = await _group(narrowed, dialect, "orders.channel")
    assert outside.refusal is not None and outside.refusal.reason is RefusalReason.UNDECLARED_DIMENSION
    assert statements == [] and outside.answer_executions == 0
    inside, statements = await _group(narrowed, dialect, "customers.region")
    assert inside.refusal is None and len(statements) == 1
    assert inside.compiled is not None and inside.compiled.dialect == dialect
    assert ("CAST(" in statements[0]) == (dialect == "TRINO"), statements[0]


@pytest.mark.asyncio
@_DIALECTS
@pytest.mark.parametrize(
    ("allowed", "code"),
    [
        ("orders.amount", RefusalReason.UNDECLARED_DIMENSION),
        ("orders.nosuch", RefusalReason.UNDECLARED_DIMENSION),
        ("reach_events.campaign", RefusalReason.UNREACHABLE_DIMENSION),
    ],
    ids=["not_a_dimension", "not_a_field", "not_reachable"],
)
async def test_allowed_dimensions_never_widen_the_reachable_declared_set(
    allowed: str, code: RefusalReason, dialect: str
) -> None:
    refused, statements = await _group(_with_allowed((allowed, "customers.region")), dialect, allowed)
    assert refused.refusal is not None and refused.refusal.reason is code, refused.refusal
    assert statements == [] and refused.answer_executions == 0


@pytest.mark.asyncio
@_DIALECTS
async def test_a_dimension_declared_after_the_metric_is_open_to_it_with_no_metric_change(dialect: str) -> None:
    assert CATALOG.metrics["sum_amount"].allowed_dimensions == ()
    before, statements = await _group(CATALOG, dialect, "customers.credit")
    assert before.refusal is not None and before.refusal.reason is RefusalReason.UNDECLARED_DIMENSION
    assert statements == []
    later = _declaring("customers", "credit")
    assert later.metrics["sum_amount"] == CATALOG.metrics["sum_amount"]
    after, statements = await _group(later, dialect, "customers.credit")
    assert after.refusal is None and len(statements) == 1
    assert after.compiled is not None and after.compiled.dialect == dialect
    assert "GROUP BY GROUPING SETS ((j0.credit), ())" in statements[0], statements[0]
