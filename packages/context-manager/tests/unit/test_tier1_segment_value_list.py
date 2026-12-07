# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On SQL, a segment condition may compare its column with a list of literals.

Set G G-02 (ADR-001's normal rheumatoid factor) is a segment whose body is ``ra IN ('-', '+-')``. In tier1 a
segment ``Filter`` whose ``value`` is a tuple of two or more literals means any of them with ``EQ`` (``IN``) and
none of them with ``NE`` (``NOT IN``), as a caller's multi-value filter does. Inside the segment's EXISTS
it renders on PostgreSQL and Trino, each literal typed as its column, and the guard admits it there with the same
rules as a caller's list. Any other operator with a list, or a literal of the wrong type, refuses with 0
executions; a list never renders as one quoted string.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.metric_evaluate import evaluate_metrics
from coa_serve.tier1.metric_types import Filter, MeasureCatalog, Op, RefusalReason

from .test_metric_evaluate import _firewall
from .test_metric_read_dialects import _trino
from .test_metric_read_sql import CATALOG

pytestmark = pytest.mark.unit

_DIALECTS = pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
_REQUEST = {"entity": "patient", "segments": [{"segment": "normal_rheumatoid_factor"}], "metrics": ["member_count"]}


def _with(*filters: Filter, dialect: str = "POSTGRESQL") -> MeasureCatalog:
    segment = dataclasses.replace(CATALOG.segments["normal_rheumatoid_factor"], filters=filters)
    catalog = dataclasses.replace(CATALOG, segments={**CATALOG.segments, "normal_rheumatoid_factor": segment})
    return catalog if dialect == "POSTGRESQL" else _trino(catalog)


class _Engine:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def __call__(self, sql: str) -> list[dict[str, object]]:
        self.statements.append(sql)
        return [{"member_count": 3}]


async def _evaluate(catalog: MeasureCatalog):  # noqa: ANN202
    engine = _Engine()
    return await evaluate_metrics(_REQUEST, catalog, engine, guard=_firewall), engine


@pytest.mark.asyncio
@_DIALECTS
@pytest.mark.parametrize(("op", "rendered"), [(Op.EQ, "IN"), (Op.NE, "NOT IN")], ids=["any", "none"])
async def test_a_list_valued_segment_condition_renders_in_its_exists_and_answers(
    op: Op, rendered: str, dialect: str
) -> None:
    catalog = _with(Filter("patient_labs.ra", op, value=("-", "+-")), dialect=dialect)
    result, engine = await _evaluate(catalog)
    assert result.refusal is None and result.answer is not None and result.answer.value == 3, result.refusal
    assert engine.statements == [result.sql] and result.answer_executions == 1
    assert f"AND s0.ra {rendered} ('-', '+-'))" in result.sql, result.sql
    assert measure_shape_error(result.sql, catalog, dialect=dialect) is None


@pytest.mark.asyncio
@_DIALECTS
async def test_a_one_value_list_is_an_equality(dialect: str) -> None:
    result, _ = await _evaluate(_with(Filter("patient_labs.ra", Op.EQ, value=("-",)), dialect=dialect))
    assert result.refusal is None and result.sql is not None and "AND s0.ra = '-')" in result.sql, result.sql


@pytest.mark.asyncio
@_DIALECTS
@pytest.mark.parametrize(
    ("value", "op"),
    [(("-", "+-"), Op.GT), (("-", 5), Op.EQ), ((), Op.EQ)],
    ids=["ordering_op", "wrong_type", "empty"],
)
async def test_a_list_with_another_operator_a_wrong_type_or_no_value_refuses_with_no_execution(
    value: tuple[object, ...], op: Op, dialect: str
) -> None:
    result, engine = await _evaluate(_with(Filter("patient_labs.ra", op, value=value), dialect=dialect))
    assert result.refusal is not None and result.refusal.reason in (
        RefusalReason.BAD_DEFINITION,
        RefusalReason.INVALID_TYPE,
    ), result.refusal
    assert engine.statements == [] and result.answer_executions == 0


@pytest.mark.parametrize(
    "condition",
    [
        "s0.ra IN (SELECT ra FROM suite_d_fm.patient_labs)",
        "s0.ra IN ('-')",
        "s0.ra IN ('-', 5)",
        "s0.nosuch IN ('-', '+-')",
    ],
    ids=["subquery", "one_literal", "mixed_types", "undeclared_field"],
)
def test_the_guard_refuses_a_tampered_list_inside_a_segment_exists(condition: str) -> None:
    sql = (
        "SELECT COUNT(DISTINCT f.patient_id) AS member_count\nFROM suite_d_fm.patients f\n"
        "WHERE EXISTS (SELECT 1 FROM suite_d_fm.patient_labs s0 WHERE s0.patient_id = f.patient_id AND "
        f"{condition})"
    )
    assert measure_shape_error(sql, CATALOG) is not None
