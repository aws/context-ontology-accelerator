# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Graph calls the one shared filter validator, coa_common.filter_options.validate, before compiling.

The conformance cases are the shared coa_common.filter_conformance (59 single filters, the
two-filter steps M1-M5 and the exact-decimal allowed values AN1-AN6), run through the graph's own entry point,
execute_measure, on sum, member-count and members reads. A case that expects a refusal must refuse with exactly that
code; a case that expects "ok" must not refuse with a validation code (a count or members read may still refuse a fact
filter for its own composition reason). The graph's local check-order code is gone. Fields as DECLARED: region on the
member (string; West, East, North), amount and quantity on the fact (decimal; quantity allows 100 and 50).

The graph engine is the seam's receiver: the handler checks the public legacy op (the Smithy values)
itself, and the reference metric-read runner sends the seam spellings (op "EQ"). So graph calls the validator with
legacy_ops="seam" explicitly, and the matrix's seam-spelling cases take the seam reading here.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from measure_support import AMOUNT, REGION, XSD
from tier1_support import typed_paths

from coa_metric_graph import measure_filters, shared_options
from coa_metric_graph.measure_runtime import execute_measure

CONFORMANCE = shared_options.load(shared_options.CHECKOUT, "filter_conformance")
VALIDATION = {"invalid_shape", "undeclared_filter", "not_in_enum", "invalid_type", "undeclared_field",
              "unsupported_composition"}  # fmt: skip
READS = {"sum": {"metrics": ["sum_amount"]}, "count": {"metrics": ["member_count"]},
         "members": {"read": "members", "maxMembers": 10}}  # fmt: skip
FILTERABLE = {
    "customers.region": {"predicate": REGION, "subject": "member", "datatype": XSD + "string",
                         "allowedValues": ["West", "East", "North"]},
    "orders.amount": {"predicate": AMOUNT, "subject": "fact", "datatype": XSD + "decimal"},
    "orders.quantity": {"predicate": AMOUNT, "subject": "fact", "datatype": XSD + "decimal",
                        "allowedValues": [100, 50]},
}  # fmt: skip
CASES = {case: (filters, expected) for case, _, filters, expected in CONFORMANCE.all_cases()}
SEAM_READING = {"C3": "ok", "TA6": "invalid_type"}  # legacy op "EQ": public not_in_enum; on the seam, its value's type


def files(tmp_path: Path) -> tuple[Path, Path, Path]:
    return typed_paths(tmp_path, filterable=FILTERABLE)


@pytest.mark.parametrize("read", sorted(READS))
@pytest.mark.parametrize("case", sorted(CASES))
def test_the_shared_matrix_through_execute_measure(tmp_path: Path, case: str, read: str) -> None:
    filters, expected = CASES[case]
    expected = SEAM_READING.get(case, expected)
    result = execute_measure(*files(tmp_path), {"segments": [{"segment": "buyers"}], **READS[read], "filters": filters})
    code = result.get("code") if result["status"] != "ok" else None
    if expected == "ok":
        assert code not in VALIDATION, (case, result)
    else:
        assert code == expected, (case, result)


def test_the_local_check_order_is_gone() -> None:
    for name in ("filter_entry", "filter_operator", "shape", "SEAM_OPS", "CUBE_FORM", "WIRE_FORM"):
        assert not hasattr(measure_filters, name), name


def test_the_validator_is_integrations() -> None:
    module = shared_options.filter_options
    assert module.validate.__module__ == "coa_common.filter_options"
    assert Path(module.__file__).name == "filter_options.py"  # type: ignore[arg-type]


def test_graph_opts_into_the_seam_reading_explicitly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    validate, read = shared_options.filter_options.validate, shared_options.filter_options.read_filters
    seen: list[tuple[str, object]] = []  # (the calling module, legacy_ops)

    def strict_validate(filters: object, fields: object, *, legacy_ops: str = "smithy") -> object:
        seen.append((sys._getframe(1).f_globals["__name__"], legacy_ops))
        return validate(filters, fields, legacy_ops=legacy_ops)  # type: ignore[arg-type]

    def strict_read(entries: object, fields: object = None, *, legacy_ops: str = "smithy") -> object:
        seen.append((sys._getframe(1).f_globals["__name__"], legacy_ops))
        return read(entries, fields, legacy_ops=legacy_ops)  # type: ignore[arg-type]

    monkeypatch.setattr(shared_options.filter_options, "validate", strict_validate)  # strict by default
    monkeypatch.setattr(shared_options.filter_options, "read_filters", strict_read)
    request = {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"],
               "filters": [{"field": "customers.region", "op": "EQ", "value": "West"}]}  # fmt: skip
    result = execute_measure(*files(tmp_path), request)
    # EVERY call graph makes asks for "seam"; validate_request's inner reading may use the strict default on
    # its copy, which spells the seam op the Smithy way
    graph = {ops for module, ops in seen if module.startswith("coa_metric_graph")}
    assert result["status"] == "ok" and graph == {"seam"}, (result, seen)
