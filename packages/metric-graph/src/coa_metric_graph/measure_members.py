# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Members reads at the measure front door: {segments, read: "members", maxMembers}.

The complete member set is read and its identities checked before it is bounded by maxMembers.
"""

from __future__ import annotations

from pathlib import Path
from typing import cast

from coa_metric_graph.admission import keys, load_catalog, load_sources, mapping, validate_request_numbers
from coa_metric_graph.compiler import compile_request, selected_source
from coa_metric_graph.measure_catalog import (
    MAX_SEGMENTS,
    RESERVED_REQUEST_MEMBERS,
    check_digits,
    check_exclusion,
    check_path_declarations,
    declared_filters,
    load_measure_catalog,
    measure_spec,
    refuse_reserved,
    resolve_request,
    segment_combination,
    segment_entries,
    segment_logic,
)
from coa_metric_graph.measure_cohort import bound_conditions, compile_cohort, is_legacy
from coa_metric_graph.measure_compiler import (
    IDENTITY_CELL,
    anchor_lines,
    exists_lines,
    filter_cell,
    iri,
    path_lines,
    with_anchor,
)
from coa_metric_graph.measure_compiler import segment_text as rendered_segments
from coa_metric_graph.measure_guard import normalized, parse, pristine_segments, raw_form, scope
from coa_metric_graph.measure_models import MeasureCompiled, MeasureSpec, SegmentLogic
from coa_metric_graph.models import AdmissionError, Compiled, Condition, Source
from coa_metric_graph.query_firewall import check_final_query
from coa_metric_graph.remote_engine import RemoteEngine, engine_rows
from coa_metric_graph.request_admission import admit, graph_call
from coa_metric_graph.runtime import QueryOperation, deadline_rows, member_result
from coa_metric_graph.sparql_parsing import parse_query

MEMBERS_READ = {"segments", "segmentLogic", "segmentGroups", "read", "maxMembers", "filters"}
UNSERVED = frozenset({"metrics", "groupBy", "timeRange"})  # a members read serves none of these
IDENTITY_KIND = "RDF_IRI"


def is_members_read(request: object) -> bool:
    """Whether a request asks for a read other than a measure; a count read is the member_count measure."""
    return isinstance(request, dict) and "read" in request and request["read"] != "count"


def max_members(raw: dict[str, object], source: Source) -> int:
    """The request's member bound: an integer from 1 to the source's trusted max_rows."""
    if "maxMembers" not in raw:
        raise AdmissionError("request_shape", "undeclared_field", "A members read needs maxMembers")
    value = raw["maxMembers"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise AdmissionError("request_shape", "invalid_type", "maxMembers must be an integer")
    if not 1 <= value <= source.max_rows:
        raise AdmissionError("request_shape", "out_of_bounds", "maxMembers must be from 1 to the source's max_rows")
    return value


def members_request(
    request: object, source: Source, limit: int = MAX_SEGMENTS
) -> tuple[list[dict[str, object]], SegmentLogic, tuple[int, ...], int]:
    """The shape checks: the segment entries (at most limit), the group logic, the exclusions and the bound."""
    raw = mapping(request, "request_shape")
    refuse_reserved(raw, RESERVED_REQUEST_MEMBERS | UNSERVED)
    keys(raw, {"segments", "read"}, MEMBERS_READ, "request_shape")
    if raw["read"] != "members":
        raise AdmissionError("request_shape", "unsupported_feature", "Only members reads are served here")
    if "segmentGroups" in raw:  # groups take the declared-class form, checked there by segment_combination
        entries, logic, _, _ = segment_combination(raw, limit)
        check_digits(source, entries, [])
        return entries, logic, (), max_members(raw, source)
    entries = segment_entries(raw["segments"], limit)
    if not entries and not raw.get("filters"):  # filters alone may define the cohort
        raise AdmissionError("request_shape", "unsupported_composition", "A graph members read needs a segment")
    logic = segment_logic(raw)
    excluded = check_exclusion(entries, logic)
    check_digits(source, entries, [])
    return entries, logic, excluded, max_members(raw, source)


def legacy_request(entries: list[dict[str, object]]) -> dict[str, object]:
    """The equivalent members read of the members/count compiler."""
    conditions = [
        {"metric": entry["segment"], **{key: entry[key] for key in ("params", "preset") if key in entry}}
        for entry in entries
    ]
    return {"conditions": conditions, "read": "members"}


def compile_members(
    metrics_path: str | Path,
    sources_path: str | Path,
    request: object,
    measures_path: str | Path | None = None,
    *,
    anchor: bool = False,
) -> tuple[Compiled | MeasureCompiled, int]:
    """Check a members read, then compile it: 1-2 AND-ed segments by the members/count compiler, else the cohort."""
    catalog = load_catalog(metrics_path)
    source = selected_source(catalog, load_sources(sources_path))
    measures = load_measure_catalog(measures_path) if measures_path is not None else None
    limit = measures.max_segments if measures is not None else MAX_SEGMENTS
    admit(catalog, measures, request, limit)
    request = graph_call(request)
    validate_request_numbers(request)
    entries, logic, excluded, bound = members_request(request, source, limit)
    if measures is not None and measures.member_class is None:  # every measure-route read needs the class
        raise AdmissionError("composition", "missing_declaration", "A graph read needs the catalog's memberClass")
    anchored = measures is not None and measures.member_class is not None  # every read on the declared class
    if cast(dict[str, object], request).get("filters") or anchored:
        return compile_filtered_members(metrics_path, sources_path, measures_path, request, bound, anchor), bound
    if "segmentGroups" in cast(dict[str, object], request):  # the cohort shapes have one flat group
        raise AdmissionError("composition", "missing_declaration", "Grouped segments need the catalog's memberClass")
    conditions = bound_conditions(catalog, entries, measures.entity if measures is not None else None)
    if is_legacy(len(entries), logic, excluded):
        return compile_request(metrics_path, sources_path, legacy_request(entries)), bound
    return compile_cohort(conditions, source, "members", logic, excluded), bound


def compile_filtered_members(
    metrics_path: str | Path,
    sources_path: str | Path,
    measures_path: str | Path | None,
    request: object,
    bound: int,
    anchor: bool = False,
) -> MeasureCompiled:
    """A members read with filters on the member's own fields, resolved as the equivalent filtered member count.

    It asks for at most ``bound + 1`` members, so a larger cohort refuses as row_limit without the engine building it.
    """
    if measures_path is None:
        raise AdmissionError("query_semantics", "unsupported_feature", "Filters need the measure catalog")
    raw = cast(dict[str, object], request)
    counted = {key: raw[key] for key in ("segments", "segmentLogic", "segmentGroups", "filters") if key in raw}
    catalog = load_catalog(metrics_path)
    source = selected_source(catalog, load_sources(sources_path))
    read = resolve_request(
        catalog, load_measure_catalog(measures_path), {**counted, "metrics": ["member_count"]}, source
    )
    if not read.conditions and all(entry.subject == "fact" for entry in read.filters):
        raise AdmissionError("request_shape", "unsupported_composition", "Fact filters alone select no member space")
    if not read.conditions and read.member_class is None:  # the declared class is the universe
        raise AdmissionError(
            "composition", "missing_declaration", "A filter-only cohort needs the catalog's memberClass"
        )
    if any(entry.subject == "fact" for entry in read.filters):
        raise AdmissionError(
            "query_semantics", "unsupported_feature", "A members read filters only the member's fields"
        )
    check_path_declarations(source, read)
    spec = measure_spec(source, read.measure, None, len(read.conditions)).model_copy(
        update={"segment_logic": read.segment_logic, "segment_group": read.segment_group, "excluded": read.excluded,
                "segment_groups": read.segment_groups,
                "member_class": read.member_class}
    )  # fmt: skip
    spec = spec.model_copy(update={"path_filters": declared_filters(source, read.filters)})
    spec = with_anchor(spec, read.conditions, anchor)
    if not anchor_covers_segments(spec):
        spec = spec.model_copy(update={"segment_text": rendered_segments(spec, read.conditions)})
    query = render_filtered_members(spec, read.conditions, source, limit=bound + 1)
    guard_filtered_members(query, spec, source, limit=bound + 1)
    return MeasureCompiled(spec=spec, conditions=read.conditions, source_id=source.id, query=query, source=source)


def anchor_covers_segments(spec: MeasureSpec) -> bool:
    """A single mandatory condition already binds the complete member set in the anchor subquery."""
    return spec.segments == 1 and spec.anchor_index == 0


def render_filtered_members(spec: MeasureSpec, conditions: tuple[Condition, ...], source: Source, *, limit: int) -> str:
    """One statement grouped by ?member, at most ``limit`` rows: the identity and filter validity cells."""
    lines = [f"SELECT ?member {IDENTITY_CELL}{filter_cell(spec)} WHERE {{", f"  GRAPH {iri(source.graph)} {{"]
    pattern = anchor_lines(spec, conditions) + path_lines(spec)
    if not anchor_covers_segments(spec):
        pattern.extend(exists_lines(spec, conditions))
    lines.extend("    " + line for line in pattern)
    lines.extend(["  }", "}", "GROUP BY ?member", f"LIMIT {limit}"])
    return "\n".join(lines)


def guard_filtered_members(query: str, spec: MeasureSpec, source: Source, *, limit: int) -> None:
    """The query must be the registered shape, rebuilt from the spec's path, segments and cells (not the renderer)."""
    algebra = parse(query)
    scope(algebra, source)
    pristine_segments(parse_query(query))
    pattern = " ".join([spec.anchor_text, *path_lines(spec), spec.segment_text])
    registered = (
        f"SELECT ?member {IDENTITY_CELL}{filter_cell(spec)} WHERE {{ GRAPH {iri(source.graph)} {{ {pattern} }} }} "
        f"GROUP BY ?member LIMIT {limit}"
    )
    if normalized(algebra) != normalized(parse(registered)) or raw_form(parse_query(query)) != raw_form(
        parse_query(registered)
    ):  # the raw parse too: translation drops the FILTER inside notEquals' NOT EXISTS
        raise AdmissionError("guard", "final_query_shape", "The members read differs from its registered shape")


def run_members(
    compiled: Compiled, bound: int, operation: QueryOperation, engine: RemoteEngine | None = None
) -> dict[str, object]:
    """One execution behind the firewall (on the engine if one is given); identities checked before the bound."""
    check_final_query(compiled.query, compiled.source)
    rows = (
        deadline_rows(compiled, operation) if engine is None else engine_rows(compiled.query, compiled.source, engine)
    )
    members = cast(tuple[str, ...], member_result(compiled, rows).members)
    if len(members) > bound:
        raise AdmissionError("execution", "row_limit", "Complete member output exceeds maxMembers")
    return {
        "status": "ok",
        "read": "members",
        "members": [{"kind": IDENTITY_KIND, "value": member} for member in members],
        "query": compiled.query,
    }
