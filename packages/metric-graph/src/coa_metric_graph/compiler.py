# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Compose one or two resolved positive conditions on a shared member."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, cast

from rdflib import URIRef

from coa_metric_graph.admission import (
    keys,
    load_catalog,
    load_sources,
    mapping,
    sequence,
    text,
    validate_request_numbers,
)
from coa_metric_graph.grammar import render_body, variables
from coa_metric_graph.guard import guard_query
from coa_metric_graph.models import AdmissionError, Catalog, Compiled, Condition, Source
from coa_metric_graph.values import bind, rdf_value

COUNT_PROJECTION = "(COUNT(DISTINCT ?member) AS ?count)"
IDENTITY_PROJECTION = "(SUM(IF(isIRI(?member), 0, 1)) AS ?invalid)"
MEMBER_ORDER = "ORDER BY ASC(isIRI(?member)) ?member"


def selected_source(catalog: Catalog, sources: dict[str, Source]) -> Source:
    """Check every requested scope against separate trusted configuration."""
    if catalog.source_id not in sources:
        raise AdmissionError("composition", "unknown_source", "The imported source is not configured")
    source = sources[catalog.source_id]
    if catalog.graph != source.graph:
        raise AdmissionError("composition", "graph_scope", "The requested graph is not the trusted graph")
    if not set(catalog.predicates) <= set(source.predicates):
        raise AdmissionError("composition", "predicate_scope", "A requested predicate is not trusted")
    return source


def resolve_conditions(catalog: Catalog, request: dict[str, object]) -> tuple[Condition, ...]:
    """Validate a strict request and normalize each occurrence's bindings."""
    keys(request, {"conditions", "read"}, {"conditions", "read"}, "binding")
    if not isinstance(request["read"], str) or request["read"] not in {"members", "count"}:
        raise AdmissionError("binding", "unsupported_read", "Only members or count reads are supported")
    raw_conditions = sequence(request["conditions"], "binding")
    if not 1 <= len(raw_conditions) <= 2:
        raise AdmissionError(
            "binding", "unsupported_composition", "Exactly one or two positive conditions are supported"
        )
    metrics = {metric.name: metric for metric in catalog.metrics}
    result: list[Condition] = []
    for value in raw_conditions:
        raw = mapping(value, "binding")
        keys(raw, {"metric"}, {"metric", "params", "preset"}, "binding")
        name = text(raw["metric"], "binding")
        if name not in metrics:
            raise AdmissionError("binding", "unknown_metric", "The selected metric is not declared")
        preset = text(raw["preset"], "binding") if "preset" in raw else None
        result.append(bind(metrics[name], mapping(raw.get("params", {}), "binding"), preset))
    if len({condition.metric.member for condition in result}) != 1:
        raise AdmissionError("composition", "incompatible_member", "Conditions declare different member identities")
    return tuple(result)


def occurrence_lines(condition: Condition, index: int) -> tuple[list[str], list[str]]:
    """Freshen every parsed variable except the shared member deterministically."""
    names = {
        name: f"c{index}_v{ordinal}"
        for ordinal, name in enumerate(sorted(variables(condition.metric.body)))
        if name != condition.metric.member
    }
    names[condition.metric.member] = "member"
    parameters = {parameter.name: parameter for parameter in condition.metric.parameters}
    values = dict(condition.values)
    # Each parameter in place as its RDF term, not a VALUES block: see grammar.render_body.
    constants = {name: rdf_value(parameters[name], values[name]) for name in parameters}
    numbers = frozenset(parameter.name for parameter in condition.metric.parameters if parameter.type == "number")
    return [], render_body(condition.metric.body, names, numbers, constants)


def render_query(conditions: tuple[Condition, ...], source: Source, read: Literal["members", "count"]) -> str:
    """Emit a single scoped SELECT using only admitted AST nodes and terms."""
    projection = "DISTINCT ?member" if read == "members" else f"{COUNT_PROJECTION} {IDENTITY_PROJECTION}"
    lines = [f"SELECT {projection} WHERE {{"]
    body_lines: list[str] = []
    for index, condition in enumerate(conditions):
        values, body = occurrence_lines(condition, index)
        body_lines.extend(values)
        body_lines.extend(body)
    lines.append(f"  GRAPH {URIRef(source.graph).n3()} {{")
    lines.extend("    " + line for line in body_lines)
    lines.extend(["  }", "}"])
    if read == "members":
        lines.append(MEMBER_ORDER)
    lines.append(f"LIMIT {source.max_rows + 1 if read == 'members' else 1}")
    return "\n".join(lines)


def compile_request(metrics_path: str | Path, sources_path: str | Path, request: object) -> Compiled:
    """Validate files and request, render a query, then guard the composed form."""
    validate_request_numbers(request)
    catalog = load_catalog(metrics_path)
    source = selected_source(catalog, load_sources(sources_path))
    raw = mapping(request, "binding")
    conditions = resolve_conditions(catalog, raw)
    read = cast(Literal["members", "count"], raw["read"])
    query = render_query(conditions, source, read)
    guard_query(query, source, read)
    return Compiled(read=read, source_id=source.id, query=query, source=source)
