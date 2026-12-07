# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Grouped and measure results use one typed tabular shape.

A successful measure read carries ``columns`` (name, role, datatype) and ``rows`` whose cells match them: a grouped
read has the dimension column first, then the measure; decimals are exact decimal strings. ``value`` and ``groups``
stay as they are (additive), and a members or count response is unchanged: no ``columns`` and no ``rows``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from coa_control_plane_server.models.evaluate_metrics_response_content import (  # type: ignore[import-untyped]
    EvaluateMetricsResponseContent,
)

from .test_evaluate_metrics_handler import CELLS, _Executor
from .test_evaluate_metrics_operators_and_numbers import _governed, _handle
from .test_evaluate_metrics_qualified_question import QUESTION, ROWS, _namespace
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

SEGMENT = [{"segment": "credit_at_least", "params": {"floor": 1}}]
REVENUE = {"name": "revenue", "role": "measure", "datatype": "decimal"}


def test_an_ungrouped_measure_read_is_one_typed_row() -> None:
    _governed()
    response, answer, _ = _handle({"entity": "customer", "segments": SEGMENT, "metrics": ["revenue"]})
    assert (answer["status"], answer["value"]) == ("ok", "180.00")
    assert (answer["columns"], answer["rows"]) == ([REVENUE], [["180.00"]])
    assert EvaluateMetricsResponseContent.from_json(response["body"]).rows == [["180.00"]]


def test_a_grouped_measure_read_puts_the_dimension_column_first() -> None:
    _namespace()
    _, answer, _ = _handle(QUESTION, executor=_Executor(ROWS))
    dimension = {"name": "orders.channel", "role": "dimension", "datatype": "string"}
    assert answer["columns"] == [dimension, REVENUE]
    assert answer["rows"] == [["store", "100.25"], ["web", "200.25"]]
    assert answer["groups"] == [{"key": "store", "value": "100.25"}, {"key": "web", "value": "200.25"}]


@pytest.mark.parametrize(
    ("read", "rows"),
    [({"read": "count"}, [{"member_count": 4}]), ({"read": "members", "maxMembers": 5}, [{"member": "C1"}])],
    ids=["count", "members"],
)
def test_a_count_or_members_response_is_unchanged(read: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    _governed()
    _, answer, _ = _handle({"entity": "customer", "segments": SEGMENT, **read}, executor=_Executor(rows))
    assert answer["status"] == "ok" and "columns" not in answer and "rows" not in answer, answer
    assert set(answer) <= {"status", "value", "members", "answerExecutions", "query"}


def test_the_cells_are_the_value_unchanged() -> None:
    """Decimals stay exact decimal strings in the cells, as in value."""
    _governed()
    big = {**CELLS, "sum_value": Decimal("12345678901234567.89")}
    _, answer, _ = _handle(
        {"entity": "customer", "segments": SEGMENT, "metrics": ["revenue"]}, executor=_Executor([big])
    )
    assert answer["rows"] == [[answer["value"]]] == [["12345678901234567.89"]]
