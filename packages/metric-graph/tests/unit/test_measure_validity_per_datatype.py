# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The validity cell checks one lexical pattern per declared datatype.

Run on a plain RDFLib operation (no ill-formed-numeric retyping), as an engine that stores literals unchanged would:
"1e5"^^xsd:decimal under a decimal+double declaration and "1.5"^^xsd:integer under an integer declaration are invalid.
A single decimal declaration keeps the reference v5 text byte for byte.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import rdflib
from measure_support import AMOUNT, PLACED, POLICY, UNITS, XSD, request, write_fixture
from rdflib import Dataset, Variable

from coa_metric_graph.measure_models import MeasureRows
from coa_metric_graph.measure_operation import measure_cell
from coa_metric_graph.measure_runtime import compile_measure, execute_measure

V5_DECIMAL = f"DATATYPE(?v) IN (<{XSD}decimal>) && REGEX(STR(?v), " + '"^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$")'


def plain(path: str, query: str) -> MeasureRows:
    """Plain RDFLib keeping stored lexical forms (no normalisation, no ill-formed-numeric retyping)."""
    normalize, rdflib.NORMALIZE_LITERALS = rdflib.NORMALIZE_LITERALS, False
    try:
        dataset = Dataset()
        dataset.parse(path, format="trig")
    finally:
        rdflib.NORMALIZE_LITERALS = normalize
    result = dataset.query(query)
    columns = tuple(str(v) for v in (result.vars or ()))
    return MeasureRows(
        columns=columns, rows=tuple(tuple(measure_cell(b.get(Variable(c))) for c in columns) for b in result.bindings)
    )


def run(tmp_path: Path, variant: str, metric: str, policy: dict, measures: dict | None = None) -> dict:
    metrics, sources, catalog = write_fixture(tmp_path, variant, policy=policy, measures=measures)
    return execute_measure(metrics, sources, catalog, request(metric, {"segment": "buyers"}), operation=plain)


def test_a_decimal_with_an_exponent_is_invalid_under_a_decimal_and_double_declaration(tmp_path: Path) -> None:
    policy = {**POLICY, AMOUNT: {"functional": True, "datatypes": [XSD + "decimal", XSD + "double"]}}
    result = run(tmp_path, "DECIMAL_EXPONENT", "max_amount", policy)
    assert (result["status"], result["code"]) == ("refused", "invalid_measure_value")


def test_an_integer_with_a_fraction_is_invalid_under_an_integer_declaration(tmp_path: Path) -> None:
    policy = {**POLICY, UNITS: {"functional": True, "datatypes": [XSD + "integer"]}}
    measures = json.loads(json.dumps({"measures": {"max_units": {"aggregate": "MAX", "fact": PLACED, "value": UNITS}}}))
    result = run(tmp_path, "UNITS", "max_units", policy, measures)
    assert (result["status"], result["code"]) == ("refused", "invalid_measure_value")


@pytest.mark.parametrize("metric", ["sum_amount", "min_amount"])
def test_a_single_decimal_declaration_keeps_the_reference_v5_text(tmp_path: Path, metric: str) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    assert V5_DECIMAL in compile_measure(metrics, sources, catalog, request(metric)).query
