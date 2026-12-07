# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import re
from pathlib import Path

import pytest

from coa_metric_graph.compiler import compile_request
from coa_metric_graph.guard import guard_query
from coa_metric_graph.models import AdmissionError

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
METRICS = EXAMPLES / "metrics.yaml"
SOURCES = EXAMPLES / "source-policy.json"
ONE = {"conditions": [{"metric": "interest", "preset": "jazz_direct"}], "read": "members"}
TWO = {
    "conditions": [
        {"metric": "soccer_demographic", "preset": "soccer_female"},
        {"metric": "interest", "preset": "jazz_direct"},
    ],
    "read": "members",
}
# The guarded comparison of a data variable with its bound parameter, now rendered in place as a constant
# (a typed literal, or a bare number once a test substitutes one).
GUARDED = re.compile(r'FILTER \(isNumeric\((\?\w+)\) && (\?\w+) >= ("[^"]*"\^\^<[^>]+>|[0-9][\w.+-]*)\)')
TAMPERED = {
    "guard_removed": lambda m: f"FILTER ({m[2]} >= {m[3]})",
    "guard_on_parameter": lambda m: f"FILTER (isNumeric({m[3]}) && {m[2]} >= {m[3]})",
    "guard_on_member": lambda m: f"FILTER (isNumeric(?member) && {m[2]} >= {m[3]})",
    "or_instead_of_and": lambda m: f"FILTER (isNumeric({m[1]}) || {m[2]} >= {m[3]})",
    "guard_without_comparison": lambda m: f"FILTER (isNumeric({m[1]}))",
    "doubled_guard": lambda m: f"FILTER (isNumeric({m[1]}) && isNumeric({m[1]}) && {m[2]} >= {m[3]})",
    "unguarded_decimal_constant": lambda m: f'FILTER ({m[2]} >= "6.0"^^<http://www.w3.org/2001/XMLSchema#decimal>)',
    "unguarded_integer_constant": lambda m: f"FILTER ({m[2]} >= 6)",
    "unguarded_double_constant": lambda m: f"FILTER ({m[2]} >= 6.0e0)",
    "unguarded_xsd_int_constant": lambda m: f'FILTER ({m[2]} >= "6"^^<http://www.w3.org/2001/XMLSchema#int>)',
    "unguarded_integer_constant_on_left": lambda m: f"FILTER (6 <= {m[2]})",
    "extra_unguarded_integer_comparison": lambda m: f"{m[0]} FILTER ({m[2]} < 9)",
}
DECIMAL_PARAMETER = '"6.0"^^<http://www.w3.org/2001/XMLSchema#decimal>'


def compiled(request: dict[str, object], read: str) -> tuple[str, object]:
    result = compile_request(METRICS, SOURCES, {**request, "read": read})
    return result.query, result.source


@pytest.mark.parametrize("request_body", [ONE, TWO], ids=["one_condition", "two_conditions"])
@pytest.mark.parametrize("read", ["members", "count"])
def test_compile_request_guards_every_numeric_comparison_with_is_numeric(
    request_body: dict[str, object], read: str
) -> None:
    query, source = compiled(request_body, read)
    assert len(GUARDED.findall(query)) == len(request_body["conditions"])
    assert all(data == guarded for guarded, data, _ in GUARDED.findall(query))
    guard_query(query, source, read)


@pytest.mark.parametrize("mutation", sorted(TAMPERED))
@pytest.mark.parametrize("read", ["members", "count"])
def test_guard_query_refuses_a_numeric_comparison_outside_the_guarded_form(mutation: str, read: str) -> None:
    query, source = compiled(TWO, read)
    tampered = GUARDED.sub(lambda match: TAMPERED[mutation](match), query, count=1)
    assert tampered != query
    with pytest.raises(AdmissionError) as caught:
        guard_query(tampered, source, read)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "unsupported_query")


@pytest.mark.parametrize("number", ["6", "6.0e0", '"6"^^<http://www.w3.org/2001/XMLSchema#int>'])
@pytest.mark.parametrize("read", ["members", "count"])
def test_guard_query_refuses_an_unguarded_comparison_with_a_non_decimal_number_parameter(
    number: str, read: str
) -> None:
    query, source = compiled(ONE, read)
    tampered = GUARDED.sub(lambda m: f"FILTER ({m[2]} >= {m[3]})", query.replace(DECIMAL_PARAMETER, number, 1))
    assert DECIMAL_PARAMETER not in tampered and "isNumeric" not in tampered
    with pytest.raises(AdmissionError) as caught:
        guard_query(tampered, source, read)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "unsupported_query")


NUMERIC_DATATYPES = (
    "decimal",
    "integer",
    "double",
    "float",
    "long",
    "int",
    "short",
    "byte",
    "nonNegativeInteger",
    "nonPositiveInteger",
    "negativeInteger",
    "positiveInteger",
    "unsignedLong",
    "unsignedInt",
    "unsignedShort",
    "unsignedByte",
)


@pytest.mark.parametrize("datatype", NUMERIC_DATATYPES)
def test_guard_query_refuses_an_unguarded_constant_of_every_xsd_numeric_datatype(datatype: str) -> None:
    query, source = compiled(ONE, "members")
    constant = f'"6"^^<http://www.w3.org/2001/XMLSchema#{datatype}>'
    tampered = GUARDED.sub(lambda m: f"FILTER ({m[2]} >= {constant})", query)
    with pytest.raises(AdmissionError) as caught:
        guard_query(tampered, source, "members")
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "unsupported_query")
