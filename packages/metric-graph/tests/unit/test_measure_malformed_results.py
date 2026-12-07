# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A result that breaks the registered shape's contract is a typed outcome, never an
untyped exception or an answer (metric-read D-M25b, D-M25d b/c: status malformed, malformed_result, stage execution)."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import request, write_fixture

from coa_metric_graph.measure_models import MeasureCell, MeasureRows
from coa_metric_graph.measure_runtime import execute_measure

UNGROUPED = ("sum", "n", "rows", "facts", "nonNumeric", "invalid")
GROUPED = ("d", *UNGROUPED, "allFacts", "anyFacts", "anyInvalid")


def lit(value: str) -> MeasureCell:
    return MeasureCell(kind="literal", value=value)


NONE = MeasureCell(kind="unbound")
TOTALS = (NONE,) * 7 + (lit("3"), lit("3"), lit("0"))
WEST = (lit("West"), lit("150"), lit("2"), lit("2"), lit("2"), lit("0"), lit("0"), NONE, NONE, NONE)

CASES = {
    "grouped facts unbound (D-M25b a)": (GROUPED, (TOTALS, WEST[:4] + (NONE,) + WEST[5:]), "region"),
    "ungrouped facts not a number (D-M25b b)": (
        UNGROUPED,
        ((lit("180"), lit("3"), lit("3"), lit("three"), lit("0"), lit("0")),),
        None,
    ),
    "missing totals row (D-M25d b)": (GROUPED, (WEST,), "region"),
    "COUNT(?v) differs from the row count": (
        UNGROUPED,
        ((lit("180"), lit("2"), lit("3"), lit("3"), lit("0"), lit("0")),),
        None,
    ),
    "duplicated totals row (D-M25d c)": (GROUPED, (TOTALS, TOTALS, WEST), "region"),
    "two ungrouped rows": (UNGROUPED, ((lit("1"),) * 6, (lit("1"),) * 6), None),
    "an IRI in a count cell": (
        UNGROUPED,
        ((lit("180"), lit("3"), lit("3"), MeasureCell(kind="iri", value="urn:x"), lit("0"), lit("0")),),
        None,
    ),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_contract_violations_are_typed_malformed_outcomes(tmp_path: Path, name: str) -> None:
    columns, rows, group_by = CASES[name]
    metrics, sources, catalog = write_fixture(tmp_path)

    def injected(path: str, query: str) -> MeasureRows:
        return MeasureRows(columns=columns, rows=rows)

    result = execute_measure(metrics, sources, catalog, request("sum_amount", group_by=group_by), operation=injected)
    assert (result["status"], result["stage"], result["code"]) == ("malformed", "execution", "malformed_result")
