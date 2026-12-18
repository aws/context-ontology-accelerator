# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Measure result cells are decoded by kind and datatype (graph measure side): an engine cell records its
literal datatype, and a count cell is accepted only as xsd:integer or a datatype derived from it (Neptune returns
xsd:int for an empty SUM, N-1); any other recorded datatype is a malformed result (malformed_result). A cell constructed
in-process
without a recorded datatype keeps the lexical integer rule."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import request, write_fixture
from rdflib import BNode, Literal, URIRef
from rdflib.namespace import RDF, XSD

from coa_metric_graph.measure_models import MeasureCell, MeasureRows
from coa_metric_graph.measure_operation import measure_cell
from coa_metric_graph.measure_runtime import execute_measure

UNGROUPED = ("sum", "n", "rows", "facts", "nonNumeric", "invalid")
MALFORMED = ("malformed", "execution", "malformed_result", None)


def answer(tmp_path: Path, count_datatype: str | None) -> object:
    def typed(value: str, datatype: str | None = str(XSD.integer)) -> MeasureCell:
        return MeasureCell.model_validate({"kind": "literal", "value": value, "datatype": datatype})

    row = (typed("180", str(XSD.decimal)), typed("3"), typed("3"), typed("3", count_datatype), typed("0"), typed("0"))

    def injected(path: str, query: str) -> MeasureRows:
        return MeasureRows(columns=UNGROUPED, rows=(row,))

    result = execute_measure(*write_fixture(tmp_path), request("sum_amount"), operation=injected)
    if result["status"] == "ok":
        return result["value"]
    return (result["status"], result["stage"], result["code"], result.get("pending"))


@pytest.mark.parametrize(
    ("count_datatype", "expected"),
    [
        (str(XSD.integer), "180.00"),
        (str(XSD.int), "180.00"),  # Neptune: SUM over an empty input is "0"^^xsd:int (NEPTUNE_RUN_20261020 N-1)
        (str(XSD.long), "180.00"),
        (str(XSD.nonNegativeInteger), "180.00"),
        (None, "180.00"),
        (str(XSD.decimal), MALFORMED),
        (str(XSD.string), MALFORMED),
        (str(XSD.double), MALFORMED),
    ],
)
def test_a_count_cell_is_accepted_only_as_xsd_integer(
    tmp_path: Path, count_datatype: str | None, expected: object
) -> None:
    assert answer(tmp_path, count_datatype) == expected


@pytest.mark.parametrize(
    ("value", "cell"),
    [
        (Literal("3", datatype=XSD.integer), {"kind": "literal", "value": "3", "datatype": str(XSD.integer)}),
        (Literal("3", datatype=XSD.decimal), {"kind": "literal", "value": "3", "datatype": str(XSD.decimal)}),
        (Literal("West"), {"kind": "literal", "value": "West", "datatype": str(XSD.string)}),
        (Literal("West", lang="en"), {"kind": "literal", "value": "West", "datatype": str(RDF.langString)}),
        (URIRef("urn:x"), {"kind": "iri", "value": "urn:x", "datatype": None}),
        (BNode("b0"), {"kind": "blank", "value": "b0", "datatype": None}),
        (None, {"kind": "unbound", "value": None, "datatype": None}),
    ],
)
def test_an_engine_cell_records_its_kind_and_literal_datatype(value: object, cell: dict[str, object]) -> None:
    assert measure_cell(value).model_dump() == cell


@pytest.mark.parametrize("value", ["Infinity", "INF", "-Infinity", "NaN"])
@pytest.mark.parametrize("datatype", [str(XSD.integer), None])
def test_a_non_finite_count_cell_is_malformed(tmp_path: Path, value: str, datatype: str | None) -> None:
    def cell(text: str, kind: str | None = str(XSD.integer)) -> MeasureCell:
        return MeasureCell.model_validate({"kind": "literal", "value": text, "datatype": kind})

    row = (cell("180", str(XSD.decimal)), cell("3"), cell("3"), cell(value, datatype), cell("0"), cell("0"))

    def injected(path: str, query: str) -> MeasureRows:
        return MeasureRows(columns=UNGROUPED, rows=(row,))

    result = execute_measure(*write_fixture(tmp_path), request("sum_amount"), operation=injected)
    assert (result["status"], result["stage"], result["code"], result.get("pending")) == MALFORMED
