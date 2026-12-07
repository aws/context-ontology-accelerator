# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The check order for a filter, on every layer: shape, field, operator, value type, allowed values.

1. Shape: missing or empty values, a non-list, a nested list (or object) value, a missing member, both forms in one
   filter: invalid_shape (and 51 values: unsupported_composition, the cap counted as submitted).
2. Field: an undeclared or non-filterable dimension is undeclared_filter, whatever its operator or value type, so the
   code never reveals whether a field exists.
3. Operator: not_in_enum.
4. Value type: invalid_type, with no coercion of any kind (a boolean, a string for a number, a number for a string).
5. Allowed values: not_in_enum.
Each case holds on measure, member-count and members reads. Fixture: tier1_support (memberClass ex:Customer).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tier1_support import typed_paths

from coa_metric_graph.measure_runtime import execute_measure

READS = {"sum": {"metrics": ["sum_amount"]}, "count": {"metrics": ["member_count"]},
         "members": {"read": "members", "maxMembers": 10}}  # fmt: skip
SHAPE = ("request_shape", "invalid_shape")
FIELD = ("query_semantics", "undeclared_filter")
OPERATOR = ("request_shape", "not_in_enum")
TYPE = ("query_semantics", "invalid_type")
ALLOWED = ("query_semantics", "not_in_enum")


def cube(dimension: str, operator: object, values: object) -> dict[str, object]:
    return {"dimension": dimension, "operator": operator, "values": values}


CASES = {
    # 1. shape, before anything about the field
    "empty_values_undeclared": (cube("nosuch", "equals", []), SHAPE),
    "nested_list_undeclared": (cube("nosuch", "equals", [["West"]]), SHAPE),
    "object_value_undeclared": (cube("nosuch", "equals", [{"v": 1}]), SHAPE),
    "non_list_values": (cube("region", "equals", "West"), SHAPE),
    "missing_values": ({"dimension": "region", "operator": "equals"}, SHAPE),
    "legacy_list_value": ({"field": "nosuch", "op": "EQ", "value": ["West"]}, SHAPE),
    # the 50-value cap belongs to the operator step, so an undeclared field wins (the shared matrix's FO6)
    "fifty_one_values": (cube("nosuch", "equals", [f"r{n}" for n in range(51)]), FIELD),
    # 2. field, before operator and value type
    "undeclared_bad_operator": (cube("nosuch", "EQUALS", ["x"]), FIELD),
    "undeclared_boolean": (cube("nosuch", "equals", [True]), FIELD),
    "undeclared_legacy": ({"field": "nosuch", "op": "eq", "value": True}, FIELD),
    "fact_only_field_not_filterable": (cube("product", "equals", ["P1"]), FIELD),
    # 3. operator, before value type
    "declared_bad_operator_boolean": (cube("region", "EQUALS", [True]), OPERATOR),
    "declared_legacy_operator": (cube("region", "eq", ["West"]), OPERATOR),
    # 4. value type, no coercion, before allowed values
    "boolean": (cube("region", "equals", [True]), TYPE),
    "number_for_string": (cube("region", "equals", [5]), TYPE),
    "string_for_number": (cube("amount", "equals", ["50"]), TYPE),
    "boolean_outside_allowed": (cube("region", "equals", [False]), TYPE),
    # 5. allowed values last
    "outside_allowed": (cube("region", "equals", ["Mars"]), ALLOWED),
}  # fmt: skip


@pytest.mark.parametrize("read", sorted(READS))
@pytest.mark.parametrize("name", sorted(CASES))
def test_the_check_order(tmp_path: Path, name: str, read: str) -> None:
    files = typed_paths(tmp_path, allowed_region=True)
    bad, expected = CASES[name]
    result = execute_measure(*files, {"segments": [{"segment": "buyers"}], **READS[read], "filters": [bad]})
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", *expected), result
