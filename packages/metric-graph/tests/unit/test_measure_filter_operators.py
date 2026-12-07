# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Filter operators and numeric filter fields, as on SQL: EQ, NE, GT, LT, GTE and
LTE on strings and exact numbers compare by value through a bound variable and a typed FILTER on a declared functional
predicate; a fact without the value never matches (SQL NULL); a value of the wrong type refuses invalid_type."""

from __future__ import annotations

import copy
from decimal import Decimal
from pathlib import Path

import pytest
from measure_support import AMOUNT, MEASURES, POLICY, REGION, SKU, XSD, write_fixture

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

BUYERS = {"segment": "buyers"}


def catalog() -> dict[str, object]:
    value = copy.deepcopy(MEASURES)
    value["filterable"] = {
        "amount": {"predicate": AMOUNT, "subject": "fact", "datatype": XSD + "decimal"},
        "region": {"predicate": REGION, "subject": "member", "datatype": XSD + "string"},
        "sku": {"predicate": SKU, "subject": "fact", "datatype": XSD + "string"},
    }
    return value


SKU_FUNCTIONAL = {**POLICY, SKU: {"functional": True, "datatypes": [XSD + "string"]}}


def answer(tmp_path: Path, metric: str, *filters: tuple[str, str, object], policy: object = SKU_FUNCTIONAL) -> object:
    request = {"segments": [BUYERS], "metrics": [metric],
               "filters": [{"field": f, "op": op, "value": v} for f, op, v in filters]}  # fmt: skip
    result = execute_measure(*write_fixture(tmp_path, measures=catalog(), policy=policy), request)
    return result["value"] if result["status"] == "ok" else (result["status"], result["stage"], result["code"])


@pytest.mark.parametrize(
    ("metric", "filters", "expected"),
    [
        ("sum_amount", [("amount", "GT", Decimal("40"))], "150.00"),  # O1 100 + O2 50
        ("sum_amount", [("amount", "GTE", Decimal("50.00"))], "150.00"),
        ("sum_amount", [("amount", "LT", 50)], "50.00"),  # O3 30 + O4 20
        ("sum_amount", [("amount", "LTE", Decimal("30"))], "50.00"),
        ("sum_amount", [("amount", "EQ", Decimal("30.0"))], "30.00"),  # by value, not lexical form
        ("order_count", [("amount", "NE", Decimal("30"))], 3),  # O1, O2, O4; O5 has no amount, so never matches
        ("sum_amount", [("region", "NE", "West")], "30.00"),
        ("sum_amount", [("sku", "GT", "A")], "70.00"),  # B (O2 50) and C (O4 20)
        ("sum_amount", [("amount", "GT", Decimal("25")), ("region", "EQ", "West")], "150.00"),  # O1, O2; O4 is 20
        ("sum_amount", [("amount", "GT", "40")], ("refused", "query_semantics", "invalid_type")),
        ("sum_amount", [("region", "GT", 5)], ("refused", "query_semantics", "invalid_type")),
    ],
)
def test_operators_compare_by_value(
    tmp_path: Path, metric: str, filters: list[tuple[str, str, object]], expected: object
) -> None:
    assert answer(tmp_path, metric, *filters) == expected


def test_the_guard_binds_an_operator_filter(tmp_path: Path) -> None:
    request = {"segments": [BUYERS], "metrics": ["sum_amount"],
               "filters": [{"field": "amount", "op": "GT", "value": Decimal("40")}]}  # fmt: skip
    compiled = compile_measure(*write_fixture(tmp_path, measures=catalog()), request)
    spec, source, query = compiled.spec, compiled.source, compiled.query  # type: ignore[union-attr]
    guard_measure_query(query, spec, source)
    with pytest.raises(AdmissionError):
        guard_measure_query(query.replace(" > ", " < ", 1), spec, source)


def test_a_compared_field_must_be_declared_functional(tmp_path: Path) -> None:
    assert answer(tmp_path, "sum_amount", ("sku", "GT", "A"), policy=POLICY) == (
        "refused", "composition", "fan_out_refused"
    )  # fmt: skip
