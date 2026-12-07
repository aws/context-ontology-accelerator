# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one check-order matrix for filter validation, run through every layer's entry point.

The cases include 59 crafted single filters, each breaking two or more rules, plus
4 controls) and its two-filter cases, with two changes: an operator that is a list or an object is a shape
error (FO3, OT5), and the steps run across all filters (M1-M5), step 3's operator, one-value and cap rules each
across all filters too (M6-M9). The exact-decimal allowed values are AN1-AN6.
Each case is ``(id, rules broken, filter or filters, expected code or "ok")``, with field roles in place of names:
``mapped`` puts the ``NAMES`` in. ``DECLARED`` is the governed fields the cases assume, in the governed model's
document form, so each layer declares them its own way. The legacy form accepts the Smithy wire spelling (eq),
not the seam spelling (EQ). Standard library only: the graph prototype loads it from the checkout.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

SH, FI, OPC, TY, AL = "invalid_shape", "undeclared_filter", "not_in_enum", "invalid_type", "not_in_enum"
UF, UC = "undeclared_field", "unsupported_composition"
MANY = [f"r{n}" for n in range(51)]


def cube(field: str, op: object, values: object) -> dict[str, object]:
    """A filter in the Smithy form."""
    return {"dimension": field, "operator": op, "values": values}


def legacy(field: str, op: object, value: object) -> dict[str, object]:
    """A filter in the legacy form."""
    return {"field": field, "op": op, "value": value}


# (id, rules broken, filter (field role placeholder), expected code)
CASES = [
    # shape + field
    ("SF1", "shape(empty)+field", cube("N", "equals", []), SH),
    ("SF2", "shape(nonlist)+field", cube("N", "equals", "x"), SH),
    ("SF3", "shape(nested)+field", cube("N", "equals", [["x"]]), SH),
    ("SF4", "shape(null)+field", cube("N", "equals", [None]), SH),
    ("SF5", "shape(missing values)+field", {"dimension": "N", "operator": "equals"}, SH),
    ("SF6", "shape(both forms)+field", {**cube("N", "equals", ["x"]), "op": "eq"}, SH),
    ("SF7", "shape(legacy null)+field", legacy("N", "eq", None), SH),
    ("SF8", "shape(object value)+field", cube("N", "equals", [{"v": 1}]), SH),
    # shape + operator
    ("SO1", "shape(empty)+operator", cube("R", "EQUALS", []), SH),
    ("SO2", "shape(null)+operator", cube("R", "EQUALS", [None]), SH),
    ("SO3", "shape(nested)+operator", cube("R", "EQUALS", [["West"]]), SH),
    ("SO4", "shape(nonlist)+operator(non-string)", cube("R", 5, "West"), SH),
    ("SO5", "shape(null)+operator(list)", cube("R", ["gt"], [None]), SH),
    ("SO6", "shape(legacy null)+operator", legacy("R", "EQUALS", None), SH),
    # shape + type / allowed
    ("ST1", "shape(null)+type", cube("R", "equals", [True, None]), SH),
    ("ST2", "shape(nested)+type+allowed", cube("R", "equals", [5, ["Mars"]]), SH),
    ("ST3", "shape(seam null)", legacy("R", "EQ", None), SH),
    # shape + field + operator (triples)
    ("SFO1", "shape(empty)+field+operator", cube("N", "EQUALS", []), SH),
    ("SFO2", "shape(null)+field+operator", cube("N", "EQUALS", [None]), SH),
    ("SFO3", "shape(nested)+field+operator(non-string)", cube("N", 5, [["x"]]), SH),
    # shape + unknown member
    ("SU1", "shape: unknown member + missing values", {"anyOf": [cube("R", "equals", ["West"])]}, UF),
    ("SU2", "shape: unknown member + empty values", {**cube("R", "equals", []), "extra": 1}, UF),
    # field + operator
    ("FO1", "field+operator", cube("N", "EQUALS", ["x"]), FI),
    ("FO2", "field+operator(non-string)", cube("N", 5, ["x"]), FI),
    ("FO3", "field+operator(list)", cube("N", ["equals"], ["x"]), SH),  # a list operator is shape
    ("FO4", "field+legacy operator", legacy("N", "LIKE", "x"), FI),
    ("FO5", "field+arity(gt 2 values)", cube("N", "gt", ["a", "b"]), FI),
    ("FO6", "field+cap(51)", cube("N", "equals", MANY), FI),
    # field + type
    ("FT1", "field+type(bool)", cube("N", "equals", [True]), FI),
    ("FT2", "field+type(legacy bool)", legacy("N", "eq", True), FI),
    ("FT3", "field+type(seam bool)", legacy("N", "EQ", True), FI),
    # field + operator + type (triple)
    ("FOT1", "field+operator+type", cube("N", "EQUALS", [True]), FI),
    ("FOT2", "field+arity+type", cube("N", "gt", [True, 5]), FI),
    # operator + type
    ("OT1", "operator+type(bool)", cube("R", "EQUALS", [True]), OPC),
    ("OT2", "operator+type(number for string)", cube("R", "EQUALS", [5]), OPC),
    ("OT3", "operator(non-string)+type", cube("R", 5, [True]), TY),
    ("OT4", "legacy operator+type", legacy("A", "LIKE", "50"), OPC),
    ("OT5", "operator(list)+type", cube("R", ["equals"], [5]), SH),  # a list operator is shape
    ("OT6", "arity+type", cube("R", "gt", [5, 6]), SH),
    ("OT7", "cap(51)+type", cube("R", "equals", [*MANY[:50], True]), UC),
    ("OT8", "operator+cap(51)", cube("R", "EQUALS", MANY), OPC),
    ("OT9", "operator+arity", cube("R", "GT", ["a", "b"]), OPC),
    # operator + allowed
    ("OA1", "operator+allowed", cube("R", "EQUALS", ["Mars"]), OPC),
    ("OA2", "legacy operator+allowed", legacy("R", "LIKE", "Mars"), OPC),
    # operator + type + allowed (triple)
    ("OTA1", "operator+type+allowed", cube("R", "EQUALS", [5, "Mars"]), OPC),
    # type + allowed
    ("TA1", "type+allowed (bool)", cube("R", "equals", [False]), TY),
    ("TA2", "type then allowed: [5, Mars]", cube("R", "equals", [5, "Mars"]), TY),
    ("TA3", "allowed then type order in list: [Mars, 5]", cube("R", "equals", ["Mars", 5]), TY),
    ("TA4", "notEquals [Mars, True]", cube("R", "notEquals", ["Mars", True]), TY),
    ("TA5", "legacy eq number for allowed string", legacy("R", "eq", 5), TY),
    ("TA6", "seam EQ number", legacy("R", "EQ", 5), OPC),  # EQ is no public op
    ("TA7", "string for number + float", cube("A", "equals", ["50", Decimal("NaN")]), TY),
    # field + type + allowed-ish (field wins)
    ("FTA1", "field+type+allowed", cube("N", "equals", [5, "Mars"]), FI),
    # all five
    ("ALL5", "shape(null)+field+operator+type+allowed", cube("N", "EQUALS", [None, True, "Mars"]), SH),
    ("ALL4", "field+operator+type+allowed", cube("N", "EQUALS", [True, "Mars"]), FI),
    # single-rule controls
    ("C1", "control: allowed only", cube("R", "equals", ["Mars"]), AL),
    ("C2", "control: ok", cube("R", "equals", ["West"]), "ok"),
    ("C3", "control: seam spelling", legacy("R", "EQ", "West"), OPC),
    ("C4", "control: type only", cube("A", "gt", ["50"]), TY),
]

MULTI = [  # each step across all filters, so a later filter's earlier step wins
    ("M1", "filter1 field, filter2 shape", [cube("N", "equals", ["x"]), cube("R", "equals", [])], SH),
    ("M2", "filter1 allowed, filter2 shape", [cube("R", "equals", ["Mars"]), cube("R", "equals", [])], SH),
    ("M3", "filter1 type, filter2 field", [cube("A", "gt", ["50"]), cube("N", "equals", ["x"])], FI),
    ("M4", "filter1 allowed, filter2 type", [cube("R", "equals", ["Mars"]), cube("A", "gt", ["50"])], TY),
    ("M5", "filter1 type, filter2 operator", [cube("A", "gt", ["50"]), cube("R", "LIKE", ["West"])], OPC),
    # Inside step 3, every operator, then every one-value rule, then every cap
    ("M6", "filter1 arity, filter2 operator", [cube("A", "gt", [1, 2]), cube("R", "EQUALS", ["West"])], OPC),
    ("M7", "filter1 cap, filter2 operator", [cube("R", "equals", MANY), cube("R", "EQUALS", ["West"])], OPC),
    ("M8", "filter1 cap, filter2 arity", [cube("R", "equals", MANY), cube("A", "gt", [1, 2])], SH),
    ("M9", "filter1 arity, filter2 cap", [cube("A", "gt", [1, 2]), cube("R", "equals", MANY)], SH),
]
NUMERIC = [  # allowed numbers compare as exact decimals; amount allows [100, 50]
    ("AN1", "100", cube("Q", "equals", [100]), "ok"),
    ("AN2", "100.0", cube("Q", "equals", [100.0]), "ok"),
    ("AN3", "100.00", cube("Q", "equals", [Decimal("100.00")]), "ok"),
    ("AN4", "50.000", cube("Q", "equals", [Decimal("50.000")]), "ok"),
    ("AN5", "30", cube("Q", "equals", [30]), AL),
    ("AN6", "'100' is a string", cube("Q", "equals", ["100"]), TY),
]


NAMES = {"R": "customers.region", "A": "orders.amount", "Q": "orders.quantity", "N": "customers.nosuch"}
DECLARED: dict[str, dict[str, Any]] = {
    "customers.region": {"datatype": "string", "filterable": True, "allowedValues": ["West", "East", "North"]},
    "orders.amount": {"datatype": "decimal", "filterable": True},
    "orders.quantity": {"datatype": "decimal", "filterable": True, "allowedValues": [100, 50]},
}


def mapped(entry: Any) -> Any:
    """A case's filter with its field roles replaced by the dataset.field names."""
    if not isinstance(entry, dict):
        return entry
    out = {k: (NAMES.get(v, v) if k in ("dimension", "field") and isinstance(v, str) else v) for k, v in entry.items()}
    if isinstance(out.get("anyOf"), list):
        out["anyOf"] = [mapped(e) for e in out["anyOf"]]
    return out


def all_cases() -> list[tuple[str, str, list[Any], str]]:
    """Every case as (id, rules, filters as sent, expected), the single-filter ones wrapped in a list."""
    single = [(c, r, [mapped(e)], x) for c, r, e, x in (*CASES, *NUMERIC)]
    return single + [(c, r, [mapped(e) for e in fs], x) for c, r, fs, x in MULTI]
