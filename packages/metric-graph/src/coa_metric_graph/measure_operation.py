# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The local RDFLib operation for measure statements, keeping unbound cells (shared by reads and registration)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import InvalidOperation, localcontext

from rdflib import BNode, Literal, URIRef, Variable

from coa_metric_graph.measure_models import MeasureCell, MeasureRows, ResultTooLarge
from coa_metric_graph.runtime import MAX_RESULT_BYTES, literal_datatype, load_trig
from coa_metric_graph.sparql_parsing import prepared_query


def measure_cell(value: object) -> MeasureCell:
    """Convert an RDFLib result value into a typed cell."""
    if value is None:
        return MeasureCell(kind="unbound")
    if isinstance(value, URIRef):
        return MeasureCell(kind="iri", value=str(value))
    if isinstance(value, Literal):
        return MeasureCell(kind="literal", value=str(value), datatype=str(literal_datatype(value)))
    return MeasureCell(kind="blank" if isinstance(value, BNode) else "literal", value=str(value))


def bounded_rows(
    columns: tuple[str, ...], bindings: Iterable[Mapping[Variable, object]]
) -> tuple[tuple[MeasureCell, ...], ...]:
    """Convert result rows, stopping as soon as their cell text passes the result byte bound."""
    rows, budget = [], MAX_RESULT_BYTES
    for binding in bindings:
        row = tuple(measure_cell(binding.get(Variable(name))) for name in columns)
        budget -= sum(len((cell.value or "").encode("utf-8", "surrogatepass")) for cell in row)
        if budget < 0:
            raise ResultTooLarge("Query result exceeds 4 MiB")
        rows.append(row)
    return tuple(rows)


def real_measure_operation(dataset_path: str, query: str) -> MeasureRows:
    """Evaluate a guarded measure SELECT on a local TriG snapshot, keeping unbound cells (result.bindings)."""
    dataset = load_trig(dataset_path)
    try:
        prepared = prepared_query(query, dict(dataset.namespaces()))
        with localcontext() as context:
            context.traps[InvalidOperation] = False
            result = dataset.query(prepared)
            columns = tuple(str(variable) for variable in (result.vars or ()))
            rows = bounded_rows(columns, result.bindings)
        return MeasureRows(columns=columns, rows=rows)
    finally:
        dataset.close()
