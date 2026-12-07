# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Graph refusals use the same public codes as SQL for the same condition.

Every refusal that emitted pending_decision now carries SQL's code and no "pending" key: final_query_shape,
malformed_result (status malformed), engine_error, missing_declaration, time_not_queryable
(QD-2's recommended name), QD-3 undeclared_calendar. An ill-typed stored filtered value, which has no SQL condition,
refuses invalid_measure_value, the graph code for an invalid stored value of a qualifying fact.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from measure_support import AMOUNT, POLICY, request, write_fixture
from test_measure_filter_validity import SKU_FUNCTIONAL, catalog
from test_measure_time import APRIL, Q2, fixture, read

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_models import MeasureCell, MeasureRows
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

FISCAL = {"period": "last_quarter", "reference": "2026-07-15T12:00:00+01:00", "calendar": "fiscal"}


def public(result: dict[str, object]) -> tuple[object, ...]:
    assert "pending" not in result, result
    return (result["status"], result["stage"], result["code"])


@pytest.mark.parametrize(
    ("variant", "metric", "time_range", "expected"),
    [
        ("TIMES_ILL", "sum_london", Q2, ("refused", "execution", "time_not_queryable")),
        ("TIMES", "sum_amount", APRIL, ("refused", "query_semantics", "time_not_queryable")),
        ("TIMES", "sum_london", FISCAL, ("refused", "query_semantics", "undeclared_calendar")),
    ],
)
def test_time_refusals_use_the_sql_codes(
    tmp_path: Path, variant: str, metric: str, time_range: object, expected: tuple[object, ...]
) -> None:
    assert public(execute_measure(*fixture(tmp_path, variant=variant), read(metric, time_range))) == expected


def test_a_malformed_result_and_an_engine_failure_use_the_sql_codes(tmp_path: Path) -> None:
    paths = write_fixture(tmp_path)
    one = MeasureCell(kind="literal", value="1")

    def ragged(path: str, query: str) -> MeasureRows:
        return MeasureRows.model_construct(
            columns=("sum", "n", "rows", "facts", "nonNumeric", "invalid"), rows=((one,) * 5,)
        )

    def failing(path: str, query: str) -> MeasureRows:
        raise RuntimeError("engine down")

    malformed = execute_measure(*paths, request("sum_amount"), operation=ragged)
    assert public(malformed) == ("malformed", "execution", "malformed_result")
    assert public(execute_measure(*paths, request("sum_amount"), operation=failing)) == (
        "refused", "execution", "engine_error")  # fmt: skip


@pytest.mark.parametrize(("change", "metric"), [({AMOUNT: {"functional": True}}, "sum_amount"), ({}, "sku_count")])
def test_missing_declarations_use_the_sql_code(tmp_path: Path, change: dict[str, object], metric: str) -> None:
    result = execute_measure(*write_fixture(tmp_path, policy={**POLICY, **change}), request(metric))
    assert public(result) == ("refused", "composition", "missing_declaration")


def test_an_unregistered_final_query_uses_the_sql_code(tmp_path: Path) -> None:
    compiled = compile_measure(*write_fixture(tmp_path), request("sum_amount"))
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(compiled.query.replace("SELECT ", "SELECT DISTINCT ", 1), compiled.spec, compiled.source)  # type: ignore[union-attr]
    payload = caught.value.payload.model_dump()
    assert "pending" not in payload and (payload["stage"], payload["code"]) == (
        "guard",
        "final_query_shape",
    )  # The guard returns a typed shape refusal.


def test_an_ill_typed_filtered_value_refuses_invalid_measure_value(tmp_path: Path) -> None:
    filters = [{"field": "amount", "op": "NE", "value": Decimal("30")}]
    paths = write_fixture(tmp_path, "ILL_TYPED", measures=catalog(), policy=SKU_FUNCTIONAL)
    result = execute_measure(
        *paths, {"segments": [{"segment": "buyers"}], "metrics": ["order_count"], "filters": filters}
    )
    assert public(result) == ("refused", "execution", "invalid_measure_value")
