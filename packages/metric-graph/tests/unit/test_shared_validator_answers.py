# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""On graph, answers through the shared validator, on every read.

Numeric allowed values compare by value, so 1000.00, 1000.0, 1E+3 and 1000 are one allowed value and answer
alike. A boolean field is filterable, takes only JSON booleans, and compares only with equals and notEquals
(any other operator is invalid_type). Item 1: the request shape, then the metric, then the
segments, then the filters. Fixture (tier1_support): C1 West (orders 150.00), C2 East (30.00), C3 West (20.00); credit
C1 1000.00, C2 500, C3 200.0 (allowed 1000 and 500); vip C1 true, C2 false, C3 true.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from measure_support import CREDIT, SCHEMA, XSD
from test_measure_filter_operators import SKU_FUNCTIONAL
from tier1_support import typed_paths

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

VIP = SCHEMA + "vip"
DATA = (
    'id:C1 ex:credit "1000.00"^^xsd:decimal ; ex:vip true . id:C2 ex:credit "500"^^xsd:decimal ; ex:vip false . '
    'id:C3 ex:credit "200.0"^^xsd:decimal ; ex:vip true .'
)
FILTERABLE = {
    "region": {"predicate": SCHEMA + "region", "subject": "member", "datatype": XSD + "string"},
    "amount": {"predicate": SCHEMA + "amount", "subject": "fact", "datatype": XSD + "decimal"},
    "credit": {"predicate": CREDIT, "subject": "member", "datatype": XSD + "decimal", "allowedValues": [1000, 500]},
}
POLICY = {**SKU_FUNCTIONAL, CREDIT: {"functional": True, "datatypes": [XSD + "decimal"]},
          VIP: {"functional": True, "datatypes": [XSD + "boolean"]}}  # fmt: skip
VIP_FIELD = {"predicate": VIP, "subject": "member", "datatype": XSD + "boolean"}  # declared only for the vip cases
READS = {"sum": {"metrics": ["sum_amount"]}, "count": {"metrics": ["member_count"]},
         "members": {"read": "members", "maxMembers": 10}}  # fmt: skip


def run(tmp_path: Path, read: str, *filters: tuple[str, str, list[object]]) -> object:
    vip = {"vip": VIP_FIELD} if any(dimension == "vip" for dimension, _, _ in filters) else {}
    files = typed_paths(tmp_path, extra=DATA, predicates=(CREDIT, VIP), policy=POLICY, filterable={**FILTERABLE, **vip})
    sent = [{"dimension": dimension, "operator": op, "values": values} for dimension, op, values in filters]
    request = {"segments": [{"segment": "buyers"}], **READS[read], "filters": sent}
    result = execute_measure(*files, request)
    if result["status"] != "ok":
        return result["status"], result.get("stage"), result.get("code")
    if read == "members":
        return [member["value"].rsplit("/", 1)[1] for member in result["members"]]
    return result["value"]


def answers(members: list[str], total: str) -> dict[str, object]:
    return {"sum": total, "count": len(members), "members": members}


C1 = answers(["C1"], "150.00")
C2 = answers(["C2"], "30.00")
C1_C2 = answers(["C1", "C2"], "180.00")
C1_C3 = answers(["C1", "C3"], "170.00")
REFUSED_ALLOWED = dict.fromkeys(READS, ("refused", "query_semantics", "not_in_enum"))
REFUSED_TYPE = dict.fromkeys(READS, ("refused", "query_semantics", "invalid_type"))

CASES = {
    # By value
    "credit_1000": (("credit", "equals", [1000]), C1),
    "credit_decimal_1000_00": (("credit", "equals", [Decimal("1000.00")]), C1),
    "credit_float_1000_0": (("credit", "equals", [1000.0]), C1),
    "credit_exponent": (("credit", "equals", [Decimal("1E+3")]), C1),
    "credit_500_000": (("credit", "equals", [Decimal("500.000")]), C2),
    "credit_list_by_value": (("credit", "equals", [Decimal("1000.0"), 500]), C1_C2),
    "credit_not_allowed": (("credit", "equals", [Decimal("200")]), REFUSED_ALLOWED),
    # Booleans
    "vip_true": (("vip", "equals", [True]), C1_C3),
    "vip_false": (("vip", "equals", [False]), C2),
    "vip_not_true": (("vip", "notEquals", [True]), C2),
    "vip_string": (("vip", "equals", ["true"]), REFUSED_TYPE),
    "vip_number": (("vip", "equals", [1]), REFUSED_TYPE),
    # a boolean takes no ordering
    **{f"vip_{op}": (("vip", op, [False]), REFUSED_TYPE) for op in ("gt", "gte", "lt", "lte")},
}


@pytest.mark.parametrize("read", sorted(READS))
@pytest.mark.parametrize("name", sorted(CASES))
def test_answers_through_the_shared_validator(tmp_path: Path, name: str, read: str) -> None:
    flt, expected = CASES[name]
    assert run(tmp_path, read, flt) == expected[read], name


BAD_FILTER = {"dimension": "nosuch", "operator": "equals", "values": ["x"]}
ORDER = {
    "shape_before_metric": ({"segments": [{"segment": "buyers"}], "metrics": ["nosuch"], "bogus": 1}, "request_shape"),
    "metric_before_segments": ({"segments": [{"segment": "nosuch"}], "metrics": ["nosuch"]}, "no metric"),
    "metric_before_filters": ({"segments": [{"segment": "buyers"}], "metrics": ["nosuch"], "filters": [BAD_FILTER]},
                              "no metric"),
    "segments_before_filters": ({"segments": [{"segment": "nosuch"}], "metrics": ["sum_amount"],
                                 "filters": [BAD_FILTER]}, "no segment"),
    "members_segments_before_filters": ({"segments": [{"segment": "nosuch"}], "read": "members", "maxMembers": 5,
                                         "filters": [BAD_FILTER]}, "no segment"),
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(ORDER))
def test_the_request_level_order(tmp_path: Path, name: str) -> None:
    request, first = ORDER[name]
    result = execute_measure(*typed_paths(tmp_path), request)
    # the shared validator's wording
    named = first == result.get("stage") or str(result.get("message")).startswith(first)
    assert result["status"] == "refused" and named, result


BOOLEAN = "<http://www.w3.org/2001/XMLSchema#boolean>"
BOOLEAN_TAMPERS = {
    "value": lambda q: q.replace(f'"true"^^{BOOLEAN}', f'"false"^^{BOOLEAN}'),
    "lexical_one": lambda q: q.replace(f'"true"^^{BOOLEAN}', f'"1"^^{BOOLEAN}'),
    "plain_string": lambda q: q.replace(f'"true"^^{BOOLEAN}', '"true"'),
}


@pytest.mark.parametrize("op", ["equals", "notEquals"])
@pytest.mark.parametrize("metric", ["sum_amount", "member_count"])
@pytest.mark.parametrize("name", sorted(BOOLEAN_TAMPERS))
def test_the_guard_checks_a_boolean_filter(tmp_path: Path, name: str, metric: str, op: str) -> None:
    files = typed_paths(tmp_path, extra=DATA, predicates=(CREDIT, VIP), policy=POLICY,
                        filterable={**FILTERABLE, "vip": VIP_FIELD})  # fmt: skip
    request = {"segments": [{"segment": "buyers"}], "metrics": [metric],
               "filters": [{"dimension": "vip", "operator": op, "values": [True]}]}  # fmt: skip
    compiled = compile_measure(*files, request)
    tampered = BOOLEAN_TAMPERS[name](compiled.query)  # type: ignore[union-attr]
    assert tampered != compiled.query, name  # type: ignore[union-attr]
    with pytest.raises(AdmissionError):
        guard_measure_query(tampered, compiled.spec, compiled.source)  # type: ignore[union-attr]
