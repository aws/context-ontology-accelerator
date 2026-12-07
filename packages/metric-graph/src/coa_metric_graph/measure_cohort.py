# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Ungrouped member counts and members reads over 1-8 segments in one flat AND/OR group.

1-2 AND-ed segments stay on the legacy members/count compiler. Beyond that, AND reuses its inline rendering (and its
guard) unchanged, and OR renders { segment } UNION { segment } under DISTINCT, so each condition only filters members.
The OR shape is guarded structurally against the members/count compiler's own patterns (cohort_guard).
"""

from __future__ import annotations

from typing import Literal

from rdflib import URIRef

from coa_metric_graph.admission import mapping, text
from coa_metric_graph.cohort_guard import guard_exclusion, guard_union
from coa_metric_graph.compiler import (
    COUNT_PROJECTION,
    IDENTITY_PROJECTION,
    MEMBER_ORDER,
    occurrence_lines,
    render_query,
)
from coa_metric_graph.guard import guard_query
from coa_metric_graph.measure_models import SegmentLogic, known_logic
from coa_metric_graph.models import AdmissionError, Catalog, Compiled, Condition, Source
from coa_metric_graph.query_firewall import check_final_query
from coa_metric_graph.values import bind

Read = Literal["members", "count"]


def is_legacy(conditions: int, logic: SegmentLogic, excluded: tuple[int, ...] = ()) -> bool:
    """Whether the legacy members/count compiler serves the read (1-2 AND-ed included segments)."""
    logic = known_logic(logic)
    return not excluded and conditions <= 2 and (logic == "AND" or conditions == 1)


def bound_conditions(
    catalog: Catalog, entries: list[dict[str, object]], entity: str | None = None
) -> tuple[Condition, ...]:
    """Bind each segment entry as the members/count compiler does; one member identity across all of them."""
    metrics = {metric.name: metric for metric in catalog.metrics}
    result: list[Condition] = []
    for entry in entries:
        name = entry["segment"]
        if name not in metrics:
            raise AdmissionError("binding", "unknown_metric", "The selected metric is not declared")
        preset = text(entry["preset"], "binding") if "preset" in entry else None
        result.append(bind(metrics[name], mapping(entry.get("params", {}), "binding"), preset))
    return same_member(tuple(result), entity)


def same_member(conditions: tuple[Condition, ...], entity: str | None = None) -> tuple[Condition, ...]:
    """One member identity across a read's conditions; a declared segment entity is the read's."""
    if len({condition.metric.member for condition in conditions}) != 1:
        raise AdmissionError("composition", "incompatible_member", "Conditions declare different member identities")
    declared = {condition.metric.entity for condition in conditions} - {None}
    if len(declared) > 1 or (entity is not None and declared - {entity}):
        raise AdmissionError("composition", "incompatible_member", "A segment's entity is not the read's entity")
    return conditions


def render_either(conditions: tuple[Condition, ...], source: Source, read: Read) -> str:
    """OR: one UNION branch per segment inside the trusted GRAPH, deduplicated by DISTINCT."""
    projection = "DISTINCT ?member" if read == "members" else f"{COUNT_PROJECTION} {IDENTITY_PROJECTION}"
    lines = [f"SELECT {projection} WHERE {{", f"  GRAPH {URIRef(source.graph).n3()} {{"]
    for index, condition in enumerate(conditions):
        values, body = occurrence_lines(condition, index)
        lines.extend(
            (["    UNION"] if index else []) + ["    {"] + ["      " + line for line in values + body] + ["    }"]
        )
    lines.extend(["  }", "}"])
    if read == "members":
        lines.append(MEMBER_ORDER)
    lines.append(f"LIMIT {source.max_rows + 1 if read == 'members' else 1}")
    return "\n".join(lines)


def render_excluding(conditions: tuple[Condition, ...], excluded: tuple[int, ...], source: Source, read: Read) -> str:
    """AND with exclusions: { the included segments, inline } FILTER NOT EXISTS { an excluded segment }.

    Excluded segments take fresh occurrence indices, so they share only ?member with the included pattern.
    """
    included = tuple(condition for index, condition in enumerate(conditions) if index not in excluded)
    lines = render_query(included, source, read).split("\n")
    start = next(index for index, line in enumerate(lines) if line.startswith("  GRAPH "))
    end = lines.index("  }", start)
    negated = [
        "    FILTER NOT EXISTS { " + " ".join(sum(occurrence_lines(conditions[index], len(included) + rank), [])) + " }"
        for rank, index in enumerate(excluded)
    ]
    inner = ["    {"] + ["  " + line for line in lines[start + 1 : end]] + ["    }"]
    return "\n".join(lines[: start + 1] + inner + negated + lines[end:])


def render_cohort(
    conditions: tuple[Condition, ...], source: Source, read: Read, logic: SegmentLogic, excluded: tuple[int, ...] = ()
) -> str:
    """The registered cohort text: the legacy inline rendering under AND, NOT EXISTS for exclusions, UNION under OR."""
    logic = known_logic(logic)
    if excluded:
        return render_excluding(conditions, excluded, source, read)
    return render_either(conditions, source, read) if logic == "OR" else render_query(conditions, source, read)


def compile_cohort(
    conditions: tuple[Condition, ...], source: Source, read: Read, logic: SegmentLogic, excluded: tuple[int, ...] = ()
) -> Compiled:
    """Render, then guard: AND passes the members/count guard; exclusions and OR their registered shapes."""
    logic = known_logic(logic)
    query = render_cohort(same_member(conditions), source, read, logic, excluded)
    if excluded:
        guard_exclusion(query, conditions, excluded, source, read)
    elif logic == "OR":
        guard_union(query, conditions, source, read)
    else:
        guard_query(query, source, read)
    check_final_query(query, source)
    return Compiled(read=read, source_id=source.id, query=query, source=source)
