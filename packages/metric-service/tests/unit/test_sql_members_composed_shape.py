# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A segments-only members read checks the composer's statement against a registered bound before the guard runs.

The composer's ``SELECT DISTINCT m.key ... WHERE [NOT] EXISTS (...)`` is not a registered ``measure_shape_error``
shape, so it is bound to one ``SELECT DISTINCT`` of one column over catalog tables with only its EXISTS semi-joins.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import sql_members

from .test_evaluate_metrics_boundaries import _sql_catalog
from .test_evaluate_metrics_sql_members import TARGETS, _call, _handle
from .test_governed_store import neptune  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

CONDITIONS = [("app", "youtube", "0.5", False), ("app", "youtube", "0.8", True)]


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT DISTINCT m.household_id FROM payroll m",
        "SELECT DISTINCT m.household_id, m.name FROM households m",
        "SELECT m.household_id FROM households m",
        "SELECT DISTINCT m.household_id FROM households m WHERE m.household_id IN (SELECT staff_id FROM payroll)",
        "SELECT DISTINCT m.household_id FROM households m; DELETE FROM households",
    ],
    ids=["other-table", "two-columns", "not-distinct", "other-subquery", "two-statements"],
)
def test_a_composed_statement_outside_the_bound_is_refused_before_it_runs(statement: str) -> None:
    _sql_catalog()
    real = sql_members.compose

    def compose(call: Any) -> Any:
        return dataclasses.replace(real(call), sql=statement)

    with (
        patch.object(sql_members, "compose", side_effect=compose),
        patch.object(sql_members, "measure_shape_error", side_effect=AssertionError("not the composer's check")),
    ):
        body, executor = _handle(_call(CONDITIONS, maxMembers=50))
    assert (body["status"], body["code"], body["answerExecutions"]) == ("refused", "final_query_shape", 0), body
    assert executor.statements == []


@pytest.mark.parametrize(
    ("conditions", "logic"),
    [(CONDITIONS, "and"), ([("app", "youtube", "0.5", False), ("brand", TARGETS["brand"][0], "0.35", False)], "or")],
    ids=["and-with-exclusion", "or"],
)
def test_a_legitimate_segments_only_read_still_runs(conditions: list[Any], logic: str) -> None:
    _sql_catalog()
    body, executor = _handle(_call(conditions, logic, maxMembers=50))
    assert (body["status"], body["answerExecutions"], len(executor.statements)) == ("ok", 1, 1), body


@pytest.mark.parametrize(
    ("table", "statement"),
    [
        ("households", "SELECT DISTINCT m.id FROM households m"),
        ("sales.households", "SELECT DISTINCT m.id FROM sales.households m"),
        (
            "awsdatacatalog.sales.households",
            "SELECT DISTINCT m.id FROM awsdatacatalog.sales.households m WHERE EXISTS "
            "(SELECT 1 FROM awsdatacatalog.sales.scores t WHERE t.id = m.id)",
        ),
    ],
    ids=["bare", "schema-qualified", "catalog-qualified"],
)
def test_a_catalog_table_is_matched_by_its_whole_qualified_name(table: str, statement: str) -> None:
    projected = SimpleNamespace(
        datasets={"h": SimpleNamespace(table=table), "s": SimpleNamespace(table=table.replace("households", "scores"))}
    )
    assert sql_members._composed_shape_error(statement, projected) is None
    other_catalog = statement.replace("awsdatacatalog.", "othercatalog.").replace("FROM households", "FROM payroll")
    if other_catalog != statement:
        assert sql_members._composed_shape_error(other_catalog, projected) is not None
