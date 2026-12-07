# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A compared filter value of the wrong form refuses QD-2 instead of being dropped (GT) or matched (NE) silently
 (data validity): the stored value must have the field's declared datatype and lexical
form, as for time values and measured values (v5)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from measure_support import write_fixture
from test_measure_filter_operators import SKU_FUNCTIONAL, catalog

from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}
QD2 = ("refused", "execution", "invalid_measure_value", None)


def answer(tmp_path: Path, variant: str, metric: str, field: str, op: str, value: object) -> object:
    request = {"segments": [BUYERS], "metrics": [metric], "filters": [{"field": field, "op": op, "value": value}]}
    result = execute_measure(*write_fixture(tmp_path, variant, measures=catalog(), policy=SKU_FUNCTIONAL), request)
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"], result.get("pending"))
    return result["value"]


@pytest.mark.parametrize(
    ("variant", "metric", "field", "op", "value", "expected"),
    [
        ("FM", "order_count", "amount", "NE", Decimal("30"), 3),
        ("ILL_TYPED", "order_count", "amount", "NE", Decimal("30"), QD2),  # "abc"^^xsd:decimal is not "not 30"
        ("NON_NUMERIC", "order_count", "amount", "NE", Decimal("30"), QD2),  # "n/a" is a string on a decimal field
        ("ILL_TYPED", "order_count", "amount", "GT", Decimal("40"), QD2),  # never dropped silently
        ("FM", "order_count", "sku", "NE", "Q", 5),
        ("SKU_INT", "order_count", "sku", "NE", "Q", QD2),  # "7"^^xsd:integer on a string field
        ("SKU_INT", "sum_amount", "sku", "GT", "A", QD2),
        ("FM", "sum_amount", "sku", "GT", "A", "70.00"),
    ],
)
def test_a_compared_value_of_the_wrong_form_refuses(
    tmp_path: Path, variant: str, metric: str, field: str, op: str, value: object, expected: object
) -> None:
    assert answer(tmp_path, variant, metric, field, op, value) == expected
