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
REQUEST = {"conditions": [{"metric": "interest", "preset": "jazz_direct"}]}
# The right operand is the bound parameter, rendered in place as a typed literal.
GUARDED = re.compile(r'FILTER \(isNumeric\((\?\w+)\) && (\?\w+) >= ("[^"]*"\^\^<[^>]+>)\)')
DECIMAL_PARAMETER = '"6.0"^^<http://www.w3.org/2001/XMLSchema#decimal>'
DATATYPES = (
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
NESTED = {
    "is_numeric_operand": lambda m: f"FILTER ({m[2]} = isNumeric({m[2]}))",
    "conjunction_operand": lambda m: f"FILTER ({m[2]} = (isNumeric({m[2]}) && {m[2]} >= {m[3]}))",
}


def compiled(read: str) -> tuple[str, object]:
    result = compile_request(METRICS, SOURCES, {**REQUEST, "read": read})
    return result.query, result.source


def typed_parameter(query: str, datatype: str) -> str:
    lexical = "-1" if datatype in {"negativeInteger", "nonPositiveInteger"} else "1"
    return query.replace(DECIMAL_PARAMETER, f'"{lexical}"^^<http://www.w3.org/2001/XMLSchema#{datatype}>', 1)


@pytest.mark.parametrize("operand", sorted(NESTED))
@pytest.mark.parametrize("read", ["members", "count"])
def test_guard_query_refuses_an_expression_as_a_comparison_operand(operand: str, read: str) -> None:
    query, source = compiled(read)
    tampered = GUARDED.sub(lambda match: NESTED[operand](match), query, count=1)
    assert tampered != query
    with pytest.raises(AdmissionError) as caught:
        guard_query(tampered, source, read)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "unsupported_query")


@pytest.mark.parametrize("datatype", DATATYPES)
@pytest.mark.parametrize("read", ["members", "count"])
def test_guard_query_admits_a_guarded_parameter_of_every_xsd_numeric_type(datatype: str, read: str) -> None:
    query, source = compiled(read)
    typed = typed_parameter(query, datatype)
    assert typed != query and GUARDED.search(typed)
    guard_query(typed, source, read)


@pytest.mark.parametrize("datatype", DATATYPES)
@pytest.mark.parametrize("read", ["members", "count"])
def test_guard_query_refuses_an_unguarded_parameter_of_every_xsd_numeric_type(datatype: str, read: str) -> None:
    query, source = compiled(read)
    unguarded = GUARDED.sub(lambda m: f"FILTER ({m[2]} >= {m[3]})", typed_parameter(query, datatype), count=1)
    with pytest.raises(AdmissionError) as caught:
        guard_query(unguarded, source, read)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "unsupported_query")
