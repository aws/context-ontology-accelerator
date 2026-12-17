# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Compile, execute and decode graph measure reads; members/count execution is unchanged (runtime.execute)."""

from __future__ import annotations

import math
import multiprocessing
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from multiprocessing.connection import Connection
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from pydantic import ValidationError

from coa_metric_graph.admission import load_catalog, load_sources, validate_request_numbers
from coa_metric_graph.compiler import compile_request, selected_source
from coa_metric_graph.measure_catalog import (
    check_date_declarations,
    check_path_declarations,
    declared_filters,
    load_measure_catalog,
    measure_spec,
    read_predicates,
    resolve_request,
)
from coa_metric_graph.measure_cohort import compile_cohort, is_legacy
from coa_metric_graph.measure_compiler import (
    cell_names,
    constant_objects,
    filter_cell,
    nullable_dimension,
    read_conditions,
    register_measure_segments,
    render_as_of,
    render_grouped,
    render_member_coverage,
    render_simple,
    render_ungrouped,
)
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_members import compile_members, is_members_read, members_answer, run_members
from coa_metric_graph.measure_models import (
    DUPLICATE_SENSITIVE,
    MEASURE_PROFILE_VERSION,
    MalformedResult,
    MeasureCell,
    MeasureCompiled,
    MeasureRows,
    MeasureSpec,
    PendingDecision,
    ResultTooLarge,
)
from coa_metric_graph.measure_operation import real_measure_operation
from coa_metric_graph.measure_registration import Registration, demoted, register_measures
from coa_metric_graph.models import AdmissionError, Compiled, QueryRows
from coa_metric_graph.query_firewall import check_final_query
from coa_metric_graph.remote_engine import (
    RemoteEngine,
    RowCapExceeded,
    binding_rows,
    engine_measure_rows,
    engine_rows,
)
from coa_metric_graph.request_admission import admit, graph_call
from coa_metric_graph.runtime import (
    CHILD_REFUSAL_STAGES,
    INTEGER_DATATYPES,
    MAX_RESULT_BYTES,
    count_result,
    dataset_iris_are_unicode,
    deadline_rows,
    is_unicode_text,
    real_query_operation,
    reap_child,
    source_snapshot,
)

MeasureOperation = Callable[[str, str], MeasureRows]
AVG_EXTRA_SCALE = 6  # input scale + 6, ROUND_HALF_EVEN


def child_measure(operation: MeasureOperation, compiled: MeasureCompiled, output: Path, connection: Connection) -> None:
    """Check and query one source snapshot in the owned child, then write the complete result."""
    try:
        snapshot = str(source_snapshot(compiled.source.dataset_path, output.parent))
        if not dataset_iris_are_unicode(snapshot):
            connection.send(("invalid_dataset", "The trusted dataset has an IRI that is not a valid Unicode string"))
            return
        result = operation(snapshot, compiled.query)
        if not isinstance(result, MeasureRows):
            raise TypeError("Trusted measure operation must return MeasureRows")
        texts = (*result.columns, *(cell.value or "" for row in result.rows for cell in row))
        if not all(is_unicode_text(text) for text in texts):
            connection.send(("invalid_member", "A result cell is not a valid Unicode string"))
            return
        encoded = result.model_dump_json().encode("utf-8")
        if len(encoded) > MAX_RESULT_BYTES:
            connection.send(("resource_limit", "Query result exceeds 4 MiB"))
        else:
            output.write_bytes(encoded)
            connection.send(("ok", ""))
    except ResultTooLarge:
        connection.send(("resource_limit", "Query result exceeds 4 MiB"))
    except Exception as error:
        connection.send(("error", type(error).__name__))
    finally:
        connection.close()


def deadline_measure_rows(compiled: MeasureCompiled, operation: MeasureOperation) -> MeasureRows:
    """Run one answer execution in an owned child bounded by the source deadline, behind the firewall."""
    check_final_query(compiled.query, compiled.source)
    context = multiprocessing.get_context("fork")
    receiver, sender = context.Pipe(duplex=False)
    with TemporaryDirectory(prefix="coa-sparql-measure-") as directory:
        output = Path(directory) / "result.json"
        process = context.Process(target=child_measure, args=(operation, compiled, output, sender))
        process.start()
        sender.close()
        try:
            if not receiver.poll(compiled.source.timeout_seconds):
                raise AdmissionError("execution", "timeout", "The configured execution deadline expired")
            try:
                status, message = receiver.recv()
            except EOFError:
                raise PendingDecision("execution", "PD-B6", "The measure engine exited without a result") from None
            if status in CHILD_REFUSAL_STAGES:
                raise AdmissionError(CHILD_REFUSAL_STAGES[status], status, message)
            if status != "ok":  # An engine failure becomes a typed execution refusal.
                raise PendingDecision("execution", "PD-B6", f"The measure operation failed ({message})")
            try:
                return MeasureRows.model_validate_json(output.read_bytes())
            except ValidationError:
                raise MalformedResult("The engine result does not match the result model") from None
        finally:
            receiver.close()
            reap_child(process)


def answer_rows(compiled: Compiled, engine: RemoteEngine | None) -> QueryRows:
    """A members/count read's rows: on the remote engine when one is given, else the local operation in a child."""
    if engine is not None:
        return engine_rows(compiled.query, compiled.source, engine)
    return deadline_rows(compiled, real_query_operation)


def answer_measure_rows(
    compiled: MeasureCompiled, operation: MeasureOperation, engine: RemoteEngine | None
) -> MeasureRows:
    """A measure read's rows: on the remote engine when one is given, else the local operation in a child."""
    if engine is not None:
        spec = compiled.spec  # the flat form is joined in written order too: its segments lead, the class is last
        selective = all(constant_objects(compiled.conditions[index]) for index in spec.anchor)  # starts at a constant
        anchored = (bool(spec.anchor) and selective) or spec.flat
        return engine_measure_rows(compiled.query, compiled.source, engine, anchored=anchored, dfe=spec.flat)
    return deadline_measure_rows(compiled, operation)


def refuse(code: str, message: str) -> AdmissionError:
    """An execution-stage refusal."""
    return AdmissionError("execution", code, message)


def number(cell: MeasureCell | None) -> Decimal | None:
    """Parse a numeric cell by value (Neptune canonicalizes lexical forms); unbound is None."""
    if cell is None or cell.kind == "unbound":
        return None
    if cell.kind != "literal" or cell.value is None:
        raise MalformedResult("Unexpected non-literal aggregate cell")
    try:
        return Decimal(cell.value)
    except InvalidOperation as error:
        raise MalformedResult("Unexpected non-numeric aggregate cell") from error


def count(cell: MeasureCell | None) -> int:
    """Read a nonnegative integer count cell; an engine cell must have an integer datatype."""
    if cell is not None and cell.datatype is not None and cell.datatype not in INTEGER_DATATYPES:
        raise MalformedResult("A count cell is not an xsd:integer")
    value = number(cell)
    if value is None or not value.is_finite() or value != value.to_integral_value() or value < 0:
        raise MalformedResult("Unexpected count cell")
    return int(value)


def rendered(value: Decimal | None, scale: int | None) -> str | None:
    """Exact decimal text, at the declared value scale when that representation is exact."""
    if value is None:
        return None
    if scale is not None:
        quantum = Decimal(1).scaleb(-scale)
        if value.quantize(quantum) == value:
            return format(value.quantize(quantum), "f")
    return format(value, "f")


TOTAL_IDENTITY_CELLS = ("anyInvalid", "allInvalid")


def identity_check(rows: list[dict[str, MeasureCell]], names: tuple[str, ...] = ("invalid",)) -> None:
    """A qualifying non-IRI member refuses, whether it is seen in a group or only in a total."""
    if any(count(row[name]) > 0 for row in rows for name in names if name in row):
        raise refuse("invalid_member", "A qualifying member is not an RDF IRI")


def validity_check(rows: list[dict[str, MeasureCell]]) -> None:
    """The time validity cell, the v5 validity (or key identity) cell, then the strict rule for unbound values."""
    if any(count(row[name]) > 0 for row in rows for name in ("badTimes", "badGroupTimes") if name in row):
        raise PendingDecision("execution", "QD-2", "A qualifying fact's time value is not of the declared form")
    if any(count(row["badFilters"]) > 0 for row in rows if "badFilters" in row):
        raise refuse("invalid_measure_value", "A qualifying fact's filtered value is not of the declared form")
    for row in rows:
        validity = row.get("nonNumeric") or row.get("badKeys")
        if validity is not None and count(validity) > 0:
            raise refuse("invalid_measure_value", "A qualifying value is not of its declared type")
    for row in rows:
        if "facts" not in row:  # a filtered member count has no fact cells
            continue
        facts = count(row["facts"])
        if facts > 0 and any(name in row and row[name].kind == "unbound" for name in ("sum", "min", "max")):
            raise refuse("invalid_measure_value", "A value aggregate is unbound while facts exist (strict decoder)")
        if "n" in row and count(row["n"]) != count(row["rows"]):
            raise MalformedResult("COUNT(?v) differs from the solution count of a functional value path")


def duplicate_check(rows: list[dict[str, MeasureCell]], spec: MeasureSpec) -> None:
    """Within-group duplicates for SUM, AVG, MIN and MAX; two time values of a fact for any aggregate."""
    if any(count(row["factTimes"]) != count(row["facts"]) for row in rows if "factTimes" in row):
        raise refuse("fan_out_detected", "A fact has two time values")
    if spec.measure.aggregate in {"COUNT_FACTS", "COUNT_DISTINCT", "MEMBER_COUNT"}:
        return
    if any(count(row["rows"]) != count(row["facts"]) for row in rows):
        raise refuse("fan_out_detected", "A fact is reached twice or has two values")


def check_cells(row: dict[str, MeasureCell], spec: MeasureSpec) -> None:
    """Identity, validity and duplicate cells, in the decoder order (MEASURES §4)."""
    check_rows([row], spec)


def check_rows(rows: list[dict[str, MeasureCell]], spec: MeasureSpec) -> None:
    """Each check runs over every row before the next, so the code never depends on group-key order."""
    identity_check(rows)
    validity_check([row for row in rows if "facts" in row or "badFilters" in row])
    duplicate_check([row for row in rows if "facts" in row], spec)


def average(spec: MeasureSpec, total: Decimal, values: int) -> dict[str, object]:
    """Exact AVG computed in COA from SUM and COUNT(value) at the declared scale."""
    places = spec.measure.scale if spec.measure.scale is not None else (spec.measure.value_scale or 0) + AVG_EXTRA_SCALE
    with localcontext() as context:
        context.prec = 80
        value = (total / values).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
    return {"avg": format(value, "f"), "sum": rendered(total, spec.measure.value_scale), "count": values}


def measure_value(row: dict[str, MeasureCell], spec: MeasureSpec) -> object:
    """The answer value; with no qualifying facts, value aggregates are null and counts are 0."""
    aggregate, facts = spec.measure.aggregate, count(row["facts"]) if "facts" in row else 0
    if aggregate == "MEMBER_COUNT":  # a filtered member count
        return count(row["count"])
    if aggregate == "COUNT_FACTS":
        return facts
    if aggregate == "COUNT_DISTINCT":
        return count(row["keys"])
    if facts == 0:
        return {"avg": None, "sum": None, "count": 0} if aggregate == "AVG" else None
    if aggregate == "AVG":
        return average(spec, number(row["sum"]) or Decimal(0), count(row["n"]))
    name = "sum" if aggregate in DUPLICATE_SENSITIVE else aggregate.lower()
    return rendered(number(row[name]), spec.measure.value_scale)


ZERO = MeasureCell(kind="literal", value="0")


def decode_simple(compiled: MeasureCompiled, rows: MeasureRows) -> object:
    """The simple form's one row of cells (none, or all unbound, when nothing qualifies).

    No identity cell is read. A value outside the declared type (``?bad``) refuses before the value is used; a SUM or
    AVG whose distinct (member, value) rows outnumber its members has a member with two values.
    """
    spec = compiled.spec
    aggregate = spec.measure.aggregate
    named = dict(zip(rows.columns, rows.rows[0], strict=True)) if rows.rows else {}

    def tally(name: str) -> int:
        cell = named.get(name)
        return 0 if cell is None or unbound(cell) else count(cell)

    if aggregate == "MEMBER_COUNT":
        return count(named["count"]) if named else 0
    if tally("bad") > 0:
        raise refuse("invalid_measure_value", "A qualifying value is not of its declared type")
    if aggregate in {"MIN", "MAX"}:
        return rendered(number(named.get(aggregate.lower())), spec.measure.value_scale)
    values = tally("n")
    if values != tally("members"):
        raise refuse("fan_out_detected", "A member has two values")
    if values == 0:
        return {"avg": None, "sum": None, "count": 0} if aggregate == "AVG" else None
    total = number(named["sum"]) or Decimal(0)
    return average(spec, total, values) if aggregate == "AVG" else rendered(total, spec.measure.value_scale)


def decode_ungrouped(compiled: MeasureCompiled, rows: MeasureRows) -> object:
    """One row (or zero rows from an engine that returns none for empty input, read as facts 0)."""
    if len(rows.rows) > 1:
        raise MalformedResult("Unexpected rows for an ungrouped measure read")
    if compiled.spec.simple:
        return decode_simple(compiled, rows)
    if not rows.rows:
        row = {name: ZERO for name in rows.columns if name not in {"sum", "min", "max"}}
        row.update({name: MeasureCell(kind="unbound") for name in ("sum", "min", "max") if name in rows.columns})
    else:
        row = dict(zip(rows.columns, rows.rows[0], strict=True))
    check_cells(row, compiled.spec)
    return measure_value(row, compiled.spec)


def decode_as_of(compiled: MeasureCompiled, rows: MeasureRows) -> tuple[object, str | None]:
    """The one as-of row (or none: no snapshot in range), decoded as an ungrouped read, and its snapshot date.

    An all-unbound row is RDFLib's empty grouped solution, read as no row.
    """
    found = [row for row in rows.rows if not all(map(unbound, row))]
    if len(found) > 1:
        raise MalformedResult("Unexpected rows for an as-of read")
    as_of = found[0][0] if found else None
    if as_of is not None and (as_of.kind != "literal" or as_of.value is None):
        raise MalformedResult("Unexpected as-of cell")
    inner = MeasureRows(columns=rows.columns[1:], rows=tuple(row[1:] for row in found))
    return decode_ungrouped(compiled, inner), as_of.value if as_of is not None else None


TOTAL_NAMES = ("allFacts", "anyFacts", "allMembers", "anyInvalid", "allInvalid", "dimMembers")


def unbound(cell: MeasureCell | None) -> bool:
    """Whether a cell is absent or unbound."""
    return cell is None or cell.kind == "unbound"


def fold_union(
    columns: tuple[str, ...], rows: MeasureRows, nullable: bool = False
) -> tuple[dict[str, MeasureCell], list[dict[str, MeasureCell]]]:
    """Split the UNION result into exactly one totals row and the group rows.

    ``nullable``: a row with an unbound key that binds group cells and no total is the NULL group (a fact without
    the dimension's value). An all-unbound row (RDFLib's empty grouped solution) is ignored; anything else is a
    contract violation.
    """
    named = [dict(zip(columns, row, strict=True)) for row in rows.rows]
    totals = [row for row in named if unbound(row.get("d")) and any(not unbound(row.get(n)) for n in TOTAL_NAMES)]
    groups = [
        row
        for row in named
        if not unbound(row.get("d")) or nullable and row not in totals and not all(map(unbound, row.values()))
    ]
    stray = [row for row in named if row not in totals and row not in groups and not all(map(unbound, row.values()))]
    if len(totals) != 1 or stray:
        raise MalformedResult("A grouped read must return exactly one totals row and group rows")
    if any(not unbound(cell) for name, cell in totals[0].items() if name not in TOTAL_NAMES):
        raise MalformedResult("The totals row binds a group cell")
    if any(not unbound(group.get(name)) for group in groups for name in TOTAL_NAMES):
        raise MalformedResult("A group row binds a total")
    keys = [group_key(group["d"]) for group in groups]
    if len(set(keys)) != len(keys):
        raise MalformedResult("A group key appears twice")
    return totals[0], groups


def expected_columns(spec: MeasureSpec) -> tuple[str, ...]:
    """The registered projection the engine result must carry, in order."""
    if spec.measure.aggregate == "MEMBER_COUNT" and spec.dimension is not None:
        return ("d", "count", "invalid", "allMembers", "allInvalid", "dimMembers")
    if spec.as_of_predicate is not None:
        return ("asOf", *cell_names(spec))
    if spec.dimension is None:
        return tuple(cell_names(spec))
    return ("d", *cell_names(spec), "allFacts", "anyFacts", "anyInvalid")


def check_columns(compiled: MeasureCompiled, rows: MeasureRows) -> None:
    """Refuse a result whose columns are not the registered projection (malformed_result)."""
    if rows.columns != expected_columns(compiled.spec):
        raise MalformedResult("The result columns differ from the registered projection")
    if any(len(row) != len(rows.columns) for row in rows.rows):
        raise MalformedResult("A result row does not match the projection's arity")


def group_key(cell: MeasureCell) -> str | None:
    """A group key is the dimension value's IRI or lexical form; None for the NULL group."""
    return None if unbound(cell) else str(cell.value)


def decode_grouped(compiled: MeasureCompiled, rows: MeasureRows) -> list[dict[str, object]]:
    """Overflow first; then per-group cells, the cross-group check (SUM/AVG) and missing values last."""
    spec = compiled.spec
    totals, groups = fold_union(rows.columns, rows, nullable_dimension(spec))
    keyed = [group for group in groups if not unbound(group.get("d"))]
    if len(groups) > spec.max_groups:  # the NULL group is a group, as SQL's LIMIT counts it
        raise refuse("row_limit", "The grouped read has more groups than max_groups")
    identity_check([totals], TOTAL_IDENTITY_CELLS)
    check_rows(groups, spec)
    group_facts, all_facts = sum(count(g["facts"]) for g in keyed), count(totals["allFacts"])
    if group_facts < all_facts:
        raise MalformedResult("The groups hold fewer facts than ?allFacts")
    if spec.measure.aggregate in DUPLICATE_SENSITIVE and group_facts > all_facts:
        raise refuse("fan_out_detected", "A fact belongs to more than one group")
    missing = count(totals["anyFacts"]) - all_facts
    if missing and not nullable_dimension(spec):
        raise refuse("incomplete_dimension", "A qualifying fact has no value for the grouping dimension")
    if missing != sum(count(g["facts"]) for g in groups if g not in keyed):
        raise MalformedResult("The NULL group does not hold the facts without a dimension value")
    ordered = [*keyed, *(group for group in groups if group not in keyed)]  # NULL last, as SQL's NULLS LAST
    return [{"key": group_key(group["d"]), "value": measure_value(group, spec)} for group in ordered]


def decode_member_coverage(compiled: MeasureCompiled, rows: MeasureRows) -> tuple[list[dict[str, object]], bool]:
    """Overflow first, then identity, then coverage; returns the groups and whether members overlap.

    Members without a value are the NULL group, listed last and counted against max_groups. Single-valued: the group
    counts must equal ?dimMembers (else incomplete_dimension), so a member counted twice cannot hide one with no value.
    Multi-valued: a member counts in each of its groups, reported as overlap. More covered members than members is
    malformed.
    """
    totals, groups = fold_union(rows.columns, rows)
    if len(groups) > compiled.spec.max_groups:
        raise refuse("row_limit", "The grouped read has more groups than max_groups")
    identity_check([totals], TOTAL_IDENTITY_CELLS)
    identity_check(groups)
    counted, members, covered = (
        sum(count(group["count"]) for group in groups),
        count(totals["allMembers"]),
        count(totals["dimMembers"]),
    )
    if not compiled.spec.multi_valued_dimension and counted != covered:
        raise refuse("incomplete_dimension", "The dimension does not cover every qualifying member exactly once")
    if counted < covered or covered > members:
        raise MalformedResult("The groups hold fewer members than have a dimension value")
    answer: list[dict[str, object]] = [{"key": group_key(g["d"]), "value": count(g["count"])} for g in groups]
    if members > covered:  # the members without a value are the NULL group, as SQL groups them
        answer.append({"key": None, "value": members - covered})
    if len(answer) > compiled.spec.max_groups:  # the NULL group is a group, as SQL's LIMIT counts it
        raise refuse("row_limit", "The grouped read has more groups than max_groups")
    return answer, counted > covered


def count_request(request: dict[str, object]) -> dict[str, object]:
    """The equivalent count read: each segment entry becomes a condition with the same params and preset."""
    entries = cast(list[dict[str, object]], request["segments"])
    conditions = [
        {"metric": entry["segment"], **{key: entry[key] for key in ("params", "preset") if key in entry}}
        for entry in entries
    ]
    return {"conditions": conditions, "read": "count"}


def compile_measure(
    metrics_path: str | Path,
    sources_path: str | Path,
    measures_path: str | Path,
    request: object,
    *,
    registration: Registration | None = None,
    anchor: bool = False,
    remote: bool | None = None,
) -> MeasureCompiled | Compiled:
    """Validate files and request, apply static checks, render the registered shape, then guard it.

    ``anchor`` adds the anchor subquery (measure_compiler.anchor_choice): only for a read the remote engine answers.
    ``remote`` is whether the remote engine answers (grouped segments become member sets); it defaults to ``anchor``.

    Ungrouped metrics: [member_count] is the members/count profile's count read, compiled unchanged.
    """
    catalog = load_catalog(metrics_path)
    source = demoted(selected_source(catalog, load_sources(sources_path)), registration)
    measures = load_measure_catalog(measures_path)
    admit(catalog, measures, request, measures.max_segments)  # the one shared request validator first
    request = graph_call(request)
    validate_request_numbers(request)
    read = resolve_request(catalog, measures, request, source)
    if registration is None:  # a registered source was checked whole, at registration
        check_date_declarations(measures, source, read_predicates(read))
    measure, dimension, conditions = read.measure, read.dimension, read.conditions
    members = measure.aggregate == "MEMBER_COUNT"
    filtered = members and bool(read.filters)  # the one-statement measure shape, filters on the member
    measured = filtered or (members and read.member_class is not None)  # every read on the declared class
    if members and not conditions and not filtered:
        raise AdmissionError("request_shape", "unsupported_composition", "A graph member count needs a segment")
    if members and read.time_window is not None:
        raise AdmissionError("query_semantics", "unsupported_feature", "Graph member counts take no time range")
    if filtered and not conditions and all(entry.subject == "fact" for entry in read.filters):
        raise AdmissionError("request_shape", "unsupported_composition", "Fact filters alone select no member space")
    if read.member_class is None:  # a segment does not bound the universe: every read needs the class
        raise AdmissionError("composition", "missing_declaration", "A graph read needs the catalog's memberClass")
    if filtered and (dimension is not None or any(entry.subject == "fact" for entry in read.filters)):
        raise AdmissionError(
            "query_semantics", "unsupported_feature", "A filtered member count is ungrouped, on the member's fields"
        )
    if members and dimension is None and not measured and read.segment_groups:
        raise AdmissionError(  # the cohort shapes have one flat group; groups take the declared-class form
            "composition", "missing_declaration", "Grouped segments need the catalog's memberClass"
        )
    if (
        members
        and dimension is None
        and not measured
        and not is_legacy(len(conditions), read.segment_logic, read.excluded)
    ):
        return compile_cohort(conditions, source, "count", read.segment_logic, read.excluded)
    if members and dimension is None and not measured:
        return compile_request(metrics_path, sources_path, count_request(cast(dict[str, object], request)))
    spec = measure_spec(source, measure, dimension, len(conditions)).model_copy(
        update={"segment_logic": read.segment_logic, "segment_group": read.segment_group, "excluded": read.excluded,
                "segment_groups": read.segment_groups, "member_class": read.member_class}  # every read
    )  # fmt: skip
    check_path_declarations(source, read)
    update = {
        "path_filters": declared_filters(source, read.filters),
        "time_window": read.time_window,
        "as_of_predicate": read.as_of_predicate,
    }
    conditions = read_conditions(conditions, bool(read.segment_groups), anchor if remote is None else remote)
    spec = register_measure_segments(spec.model_copy(update=update), conditions, anchor)
    render = render_ungrouped if dimension is None else render_member_coverage if members else render_grouped
    render = render_as_of if read.as_of_predicate is not None else render
    render = render_simple if spec.simple else render
    query = render(spec, conditions, source)
    guard_measure_query(query, spec, source)
    return MeasureCompiled(spec=spec, conditions=conditions, source_id=source.id, query=query, source=source)


@contextmanager
def _member_row_limit(bound: int, columns: tuple[str, ...]) -> Iterator[None]:
    """Prove overflow from the bounded sentinel without materializing rows beyond the decoder cap."""
    try:
        yield
    except RowCapExceeded as error:
        if error.columns != columns:
            raise MalformedResult("Unexpected members read columns") from error
        if len(error.bindings) != bound + 1:
            raise
        rows = (
            tuple(MeasureCell(kind=k, value=v, datatype=d) for k, v, d in row)
            for row in binding_rows(columns, error.bindings)
        )
        if len(_distinct_members(rows, grouped=len(columns) > 1)) > bound:
            raise refuse("row_limit", "Complete member output exceeds maxMembers") from error
        raise


def _distinct_members(rows: Iterable[Sequence[MeasureCell]], *, grouped: bool) -> set[str]:
    members: set[str] = set()
    observed = 0
    for row in rows:
        member = row[0]
        if not grouped and member.kind == "unbound":
            raise MalformedResult("The member result has no bound member")
        if member.kind != "iri" or (grouped and count(row[1]) > 0):
            raise refuse("invalid_member", "A qualifying member is not an RDF IRI")
        if len(row) > 2 and count(row[2]) > 0:
            raise refuse("invalid_measure_value", "A qualifying member's filtered value is not of the declared form")
        members.add(cast(str, member.value))
        observed += 1
    if grouped and observed != len(members):
        raise MalformedResult("A member appears twice in a members read grouped by member")
    return members


def _member_columns(compiled: Compiled | MeasureCompiled) -> tuple[str, ...]:
    if isinstance(compiled, MeasureCompiled) and not compiled.spec.simple:
        return ("member", "invalid", *(("badFilters",) if filter_cell(compiled.spec) else ()))
    return ("member",)


def filtered_members(
    compiled: MeasureCompiled, bound: int, operation: MeasureOperation, engine: RemoteEngine | None = None
) -> dict[str, object]:
    """One execution; every member must be an IRI with well-formed filter values, and fit both bounds."""
    rows = answer_measure_rows(compiled, operation, engine)
    if compiled.spec.simple:
        return simple_members(compiled, bound, rows)
    if rows.columns != _member_columns(compiled):
        raise MalformedResult("Unexpected members read columns")
    empty = len(rows.rows) == 1 and all(cell.kind == "unbound" for cell in rows.rows[0])  # RDFLib's empty group
    members = _distinct_members(() if empty else rows.rows, grouped=True)
    return members_answer(members, bound, compiled)


def simple_members(compiled: MeasureCompiled, bound: int, rows: MeasureRows) -> dict[str, object]:
    """The simple members read: distinct member cells only; one that is not an IRI refuses when it is returned."""
    if rows.columns != ("member",) or any(len(row) != 1 for row in rows.rows):
        raise MalformedResult("Unexpected members read columns")
    members: set[str] = set()
    for (cell,) in rows.rows:
        if cell.kind != "iri" or cell.value is None:
            raise refuse("invalid_member", "A qualifying member is not an RDF IRI")
        members.add(cell.value)
    if len(members) != len(rows.rows):
        raise MalformedResult("A member appears twice in a distinct members read")
    return members_answer(members, bound, compiled)


def request_deadline(budget_seconds: float | None, clock: Callable[[], float] = time.monotonic) -> float | None:
    """The request's one deadline; a budget that is not a finite number is refused."""
    if budget_seconds is None:
        return None
    # Fail closed on a budget outside its annotation (untrusted input); widen the annotation to object (rps).
    if (
        isinstance(budget_seconds, bool)
        or not isinstance(budget_seconds, (int, float))  # type: ignore[redundant-expr]
        or not math.isfinite(budget_seconds)
    ):
        raise AdmissionError("configuration", "invalid_type", "budget_seconds must be a finite number of seconds")
    return clock() + budget_seconds


def within[Read: Compiled | MeasureCompiled](
    compiled: Read, deadline: float | None, clock: Callable[[], float] = time.monotonic
) -> Read:
    """The read under the request's one deadline: refused once it passed, else the budget left bounds it."""
    if deadline is None:
        return compiled
    left = deadline - clock()
    if left <= 0:
        raise AdmissionError("execution", "deadline_exhausted", "The request's deadline passed before submission")
    source = compiled.source.model_copy(update={"timeout_seconds": min(compiled.source.timeout_seconds, left)})
    return cast(Read, compiled.model_copy(update={"source": source}))


def execute_measure(
    metrics_path: str | Path,
    sources_path: str | Path,
    measures_path: str | Path,
    request: object,
    *,
    operation: MeasureOperation | None = None,
    registration: Registration | None = None,
    budget_seconds: float | None = None,
    engine: RemoteEngine | None = None,
    clock: Callable[[], float] = time.monotonic,
    anchor: bool | None = None,
) -> dict[str, object]:
    """Return a typed refusal or the complete measure answer from exactly one answer execution.

    budget_seconds is the caller's remaining time: one deadline for compilation and execution. With an
    engine (the deployed route) every execution runs there behind the firewall, never on the local dataset. The
    deadline is read on ``clock``. ``anchor`` defaults to whether an engine answers: the anchor is a plan hint for
    the remote engine, and RDFLib evaluates its join as a nested loop.
    """
    anchor = engine is not None if anchor is None else anchor
    try:
        deadline = request_deadline(budget_seconds, clock)
        if is_members_read(request):
            compiled_members, bound = compile_members(metrics_path, sources_path, request, measures_path, anchor=anchor)
            members = within(compiled_members, deadline, clock)
            with _member_row_limit(bound, _member_columns(members)):
                if isinstance(members, MeasureCompiled):
                    read = filtered_members(members, bound, operation or real_measure_operation, engine)
                else:
                    read = run_members(members, bound, real_query_operation, engine)
            return {**read, "profile": MEASURE_PROFILE_VERSION}
        compiled = within(
            compile_measure(
                metrics_path,
                sources_path,
                measures_path,
                request,
                registration=registration,
                anchor=anchor,
                remote=engine is not None,
            ),
            deadline,
            clock,
        )
        if isinstance(compiled, Compiled):
            check_final_query(compiled.query, compiled.source)
            counted = count_result(compiled, answer_rows(compiled, engine))
            return {
                "status": "ok",
                "profile": MEASURE_PROFILE_VERSION,
                "metric": "member_count",
                "value": counted.count,
                "query": compiled.query,
            }
        rows = answer_measure_rows(compiled, operation or real_measure_operation, engine)
        check_columns(compiled, rows)
        answer: dict[str, object] = {"status": "ok", "profile": compiled.profile, "metric": compiled.spec.measure.name}
        if compiled.spec.measure.aggregate == "MEMBER_COUNT" and compiled.spec.dimension is not None:
            answer["groups"], answer["overlap"] = decode_member_coverage(compiled, rows)
        elif compiled.spec.as_of_predicate is not None:
            answer["value"], answer["as_of"] = decode_as_of(compiled, rows)
        elif compiled.spec.dimension is None:
            answer["value"] = decode_ungrouped(compiled, rows)
        else:
            answer["groups"] = decode_grouped(compiled, rows)
        if compiled.spec.dimension is not None and compiled.spec.dimension.grain is not None:
            answer["grain"] = compiled.spec.dimension.grain
        window = compiled.spec.time_window
        if window is not None:
            answer["resolved_range"] = {"start": window.reported[0], "end": window.reported[1]}
        return {**answer, "query": compiled.query}
    except AdmissionError as error:
        return error.payload.model_dump(mode="json")


def compiled_query(
    metrics_path: str | Path,
    sources_path: str | Path,
    measures_path: str | Path,
    request: object,
    *,
    registration: Registration | None = None,
    anchor: bool = False,
) -> Compiled | MeasureCompiled:
    """The read ``execute_measure`` would submit, compiled and through the final-query firewall; never executed.

    Raises the AdmissionError ``execute_measure`` returns as its refusal before execution. ``anchor`` as there: on
    for the read the remote engine would answer.
    """
    if is_members_read(request):
        compiled: Compiled | MeasureCompiled = compile_members(
            metrics_path, sources_path, request, measures_path, anchor=anchor
        )[0]
    else:
        compiled = compile_measure(
            metrics_path, sources_path, measures_path, request, registration=registration, anchor=anchor
        )
    check_final_query(compiled.query, compiled.source)
    return compiled


def compile_query(
    metrics_path: str | Path,
    sources_path: str | Path,
    measures_path: str | Path,
    request: object,
    *,
    registration: Registration | None = None,
) -> dict[str, object]:
    """The SPARQL ``execute_measure`` would submit for ``request``, never executed; or its typed refusal.

    The same validator, compiler and final-query firewall run as on an execution, so the query returned is the one
    an evaluation hands to its engine, and a refusal here is the one it returns before execution.
    """
    try:
        compiled = compiled_query(metrics_path, sources_path, measures_path, request, registration=registration)
    except AdmissionError as error:
        return error.payload.model_dump(mode="json")
    return {"status": "ok", "profile": MEASURE_PROFILE_VERSION, "query": compiled.query}


__all__ = [
    "compile_measure",
    "compile_query",
    "compiled_query",
    "execute_measure",
    "real_measure_operation",
    "register_measures",
]
