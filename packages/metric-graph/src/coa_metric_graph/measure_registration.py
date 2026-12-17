# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Relationship registration probes: early warning only. A failing probe demotes its declaration to undeclared.

Each probe is a final query: the execution firewall checks it before it runs, and one it refuses is never run and
fails closed like an unreadable one.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from rdflib import URIRef

from coa_metric_graph.admission import load_catalog, load_sources
from coa_metric_graph.compiler import selected_source
from coa_metric_graph.measure_catalog import check_date_declarations, load_measure_catalog
from coa_metric_graph.measure_models import MeasureCatalog
from coa_metric_graph.measure_operation import real_measure_operation
from coa_metric_graph.models import AdmissionError, Frozen, PredicatePolicy, Source
from coa_metric_graph.query_firewall import check_final_query

Declaration = Literal["functional", "inverseFunctional"]


class ProbeWarning(Frozen):
    """A declaration the data contradicted at registration."""

    predicate: str
    declaration: Declaration
    witnesses: int


class Registration(Frozen):
    """The probes' outcome for one trusted source; consumed by compile_measure."""

    source_id: str
    warnings: tuple[ProbeWarning, ...]


def probed_declarations(source: Source, measures: MeasureCatalog) -> list[tuple[str, Declaration]]:
    """Every declared cardinality the catalog's measures, dimensions and time fields rely on."""
    policy = {item.predicate: item for item in source.predicate_policy}

    def relied(predicate: str, kind: Declaration) -> bool:
        declared = policy.get(predicate, PredicatePolicy(predicate=predicate))
        return declared.functional if kind == "functional" else declared.inverse_functional

    used: list[tuple[str, Declaration]] = []
    for item in measures.measures:  # a fact hop has one node before it; a dimension hop one node after it
        used += [(step.predicate, "functional" if step.inverse else "inverseFunctional") for step in item.fact_path]
        used += [(item.value, "functional")] if item.value else []
    for dimension in measures.dimensions:
        used += [(step.predicate, "inverseFunctional" if step.inverse else "functional") for step in dimension.path]
    used += [(item.predicate, "functional") for item in measures.dimensions]
    used += [(item.predicate, "functional") for item in measures.time_fields]
    return sorted({(predicate, kind) for predicate, kind in used if relied(predicate, kind)})


def probe_query(graph: str, predicate: str, declaration: Declaration) -> str:
    """Subjects with two objects (functional) or objects with two subjects (inverse-functional)."""
    p, g = URIRef(predicate).n3(), URIRef(graph).n3()
    pattern = f"?s {p} ?a . ?s {p} ?b ." if declaration == "functional" else f"?a {p} ?o . ?b {p} ?o ."
    return f"SELECT (COUNT(*) AS ?witnesses) WHERE {{ GRAPH {g} {{ {pattern} FILTER (!sameTerm(?a, ?b)) }} }}"


def probe_witnesses(source: Source, query: str) -> int:
    """How many witnesses contradict the declaration; a probe the firewall refuses, or an unreadable one, counts one."""
    try:
        check_final_query(query, source)
    except AdmissionError:
        return 1
    rows = real_measure_operation(source.dataset_path, query)
    cell = rows.rows[0][0] if rows.rows else None
    value = cell.value if cell is not None else None
    return int(value) if value is not None and value.isdecimal() else 1


def register_measures(metrics_path: str | Path, sources_path: str | Path, measures_path: str | Path) -> Registration:
    """Run the cardinality probes against the trusted source as it is now."""
    catalog = load_catalog(metrics_path)
    source = selected_source(catalog, load_sources(sources_path))
    measures = load_measure_catalog(measures_path)
    check_date_declarations(measures, source)
    warnings = []
    for predicate, declaration in probed_declarations(source, measures):
        witnesses = probe_witnesses(source, probe_query(source.graph, predicate, declaration))
        if witnesses:
            warnings.append(ProbeWarning(predicate=predicate, declaration=declaration, witnesses=witnesses))
    return Registration(source_id=source.id, warnings=tuple(warnings))


def demoted(source: Source, registration: Registration | None) -> Source:
    """The source with every contradicted declaration demoted to undeclared."""
    if registration is None:
        return source
    if registration.source_id != source.id:
        raise AdmissionError("configuration", "stale_registration", "The registration is for another source")
    flags = {"functional": "functional", "inverseFunctional": "inverse_functional"}
    policy = list(source.predicate_policy)
    for warning in registration.warnings:
        policy = [
            item.model_copy(update={flags[warning.declaration]: False}) if item.predicate == warning.predicate else item
            for item in policy
        ]
    return source.model_copy(update={"predicate_policy": tuple(policy)})
