# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Typed carriers for graph measure reads (a separate, versioned profile beside members/count)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal, cast, get_args

from coa_metric_graph.models import AdmissionError, Condition, Frozen, Refused, Source

Aggregate = Literal["SUM", "AVG", "MIN", "MAX", "COUNT_FACTS", "COUNT_DISTINCT", "MEMBER_COUNT"]
VALUE_AGGREGATES: frozenset[str] = frozenset({"SUM", "AVG", "MIN", "MAX"})
DUPLICATE_SENSITIVE: frozenset[str] = frozenset({"SUM", "AVG"})
MEASURE_PROFILE_VERSION = "coa.graph-measures/0.1.0"


Subject = Literal["member", "fact"]


SegmentLogic = Literal["AND", "OR"]


def known_logic(logic: object) -> SegmentLogic:
    """The compiler's own logic check: only AND and OR compile, and nothing defaults."""
    if not isinstance(logic, str) or logic not in get_args(SegmentLogic):
        raise AdmissionError("request_shape", "not_in_enum", "segmentLogic must be AND or OR")
    return cast(SegmentLogic, logic)


class FixedTerm(Frozen):
    """A trusted constant: an IRI, or a literal with its declared datatype."""

    iri: str | None = None
    literal: str | None = None
    datatype: str | None = None


class PathFilter(Frozen):
    """A fixed-object triple on the fact or the member: ?f <predicate> term or ?member <predicate> term."""

    subject: Subject
    predicate: str
    term: FixedTerm
    op: str = "EQ"  # EQ on an IRI or string is a fixed-object triple; any other compares a bound value
    terms: tuple[FixedTerm, ...] = ()  # IN and NOT_IN: every value, in canonical order (term is the first)
    stored: str | None = None  # the field's declared datatype ("iri" or an XSD IRI) a compared value must have
    declared: tuple[str, ...] = ()  # the source policy's datatypes for the predicate; they win over stored
    path: tuple[Hop, ...] = ()  # hops from the subject to the node that holds the predicate (a reached dataset's field)


class SegmentFilter(Frozen):
    """A mandatory member filter: a declared segment with its bound values, applied as an EXISTS segment."""

    segment: str
    params: tuple[tuple[str, object], ...] = ()
    preset: str | None = None


class Filterable(Frozen):
    """A field a caller may filter on with equality: a single triple from the fact or the member."""

    name: str
    predicate: str
    subject: Subject
    datatype: str
    allowed_values: tuple[str, ...] = ()  # the typed terms a filter value must be one of; empty: any
    path: tuple[Hop, ...] = ()  # hops from the fact to the node that holds the predicate (a reached dataset's field)
    dataset: str | None = None  # a reached field's fact dataset, where its path starts


class TimeField(Frozen):
    """A declared time field on the fact: ?f <predicate> ?ts, a date or a dateTime."""

    name: str
    predicate: str
    datatype: Literal["date", "dateTime"]
    grains: tuple[str, ...]
    default_grain: str | None = None
    local_values: bool = False
    stored_timezone: str | None = None
    bucket_years: tuple[int, int] | None = None  # the local years [from, to) a grouping without a range covers


class Hop(Frozen):
    """One step of a fact path away from the member: ?from <predicate> ?to, or ?to <predicate> ?from when inverse."""

    predicate: str
    inverse: bool = False


def hop_triples(hops: tuple[Hop, ...], nodes: list[str]) -> list[tuple[str, str, str]]:
    """Each hop as a (subject, predicate, object) triple between consecutive nodes, reversed when inverse."""
    return [
        (later, hop.predicate, earlier) if hop.inverse else (earlier, hop.predicate, later)
        for hop, earlier, later in zip(hops, nodes[:-1], nodes[1:], strict=True)
    ]


def path_triples(path: tuple[Hop, ...], prefix: str = "") -> list[tuple[str, str, str]]:
    """The fact path as (subject, predicate, object) variable names from ?member to ?f, through ?f1, ?f2, ..."""
    if not path:
        return []
    return hop_triples(path, ["member", *(f"{prefix}f{index}" for index in range(1, len(path))), f"{prefix}f"])


def filter_triples(
    entry: PathFilter, owner: str, index: int, prefix: str = ""
) -> tuple[list[tuple[str, str, str]], str]:
    """A filter's hops as (subject, predicate, object) names from its owner, and the node that holds its predicate."""
    nodes = [owner, *(f"{prefix}ph{index}_{step}" for step in range(1, len(entry.path) + 1))]
    hops = [
        (later, hop.predicate, earlier) if hop.inverse else (earlier, hop.predicate, later)
        for hop, earlier, later in zip(entry.path, nodes[:-1], nodes[1:], strict=True)
    ]
    return hops, nodes[-1]


class Measure(Frozen):
    """A governed measure on a fact path from ?member to ?f (no hop: the member's own dataset), then ?f <value> ?v."""

    name: str
    aggregate: Aggregate
    fact_path: tuple[Hop, ...] = ()
    dataset: str | None = None  # the fact dataset: a fact-side field of another dataset is not on this path
    value: str | None = None
    key: str | None = None
    value_scale: int | None = None
    scale: int | None = None
    filters: tuple[PathFilter, ...] = ()
    segment_filters: tuple[SegmentFilter, ...] = ()
    time_dimension: str | None = None
    timezone: str | None = None
    time_semantics: Literal["EVENT", "AS_OF"] | None = None
    default_time_grain: str | None = None
    allowed_dimensions: tuple[str, ...] = ()  # narrows the catalog's dimensions; empty does not narrow
    allowed_filters: tuple[str, ...] = ()
    grain: Literal["FACT", "MEMBER"] = "FACT"
    field_on: Subject = "fact"  # a measured field on the member fans out over the facts
    refusal: str | None = None  # why reads of this measure are refused, while the catalog loads


class Dimension(Frozen):
    """A declared dimension: ?member <predicate> ?d, or ?f <predicate> ?d on the fact, at the end of its ``path``."""

    name: str
    predicate: str
    subject: Subject = "member"
    through: str | None = None  # one intermediate hop from the subject; checked, never rendered
    path: tuple[Hop, ...] = ()  # rendered hops from the subject to the node that holds the predicate
    dataset: str | None = None  # a fact-side dimension's fact dataset, where its path starts
    reachable: bool = True  # False: the hop is not a declared relationship
    grain: str | None = None
    buckets: tuple[tuple[str, str, str], ...] = ()  # (key, lower bound, upper bound) as rendered terms
    stored_utc: bool = False  # a localValues time field stored in UTC: compared as UTC instants


def dimension_triples(dimension: Dimension, owner: str, value: str, prefix: str = "") -> list[tuple[str, str, str]]:
    """The dimension as variable-name triples: its hops from the owner, then its predicate to the value."""
    nodes = [owner, *(f"{prefix}dh{index}" for index in range(1, len(dimension.path) + 1))]
    return [*hop_triples(dimension.path, nodes), (nodes[-1], dimension.predicate, value)]


class Join(Frozen):
    """A declared many-to-one dataset join and the graph predicate that renders it."""

    predicate: str
    from_dataset: str
    to_dataset: str


class MeasureCatalog(Frozen):
    """Admitted measures, dimensions, filterable fields and time fields."""

    measures: tuple[Measure, ...]
    dimensions: tuple[Dimension, ...]
    filterable: tuple[Filterable, ...] = ()
    fields: tuple[Filterable, ...] = ()  # declared fields a metric's allowedFilters may admit
    time_fields: tuple[TimeField, ...] = ()
    relationships: tuple[str, ...] | None = None  # declared join predicates; None: not declared, no reach check
    joins: tuple[Join, ...] = ()
    max_segments: int = 8
    member_class: str | None = None  # the entity's class: filtered counts and members select its instances
    entity: str = "member"  # the entity a call names, which a graph call leaves out


class TimeWindow(Frozen):
    """A resolved time range on the fact's time value: lower <= ?ts < upper, as typed literals."""

    predicate: str
    datatype: str
    lower: str
    upper: str
    reported: tuple[str, str]
    dates: tuple[str, str] = ("", "")  # the range as local ISO dates [start, end)
    form: Literal["date", "offset", "local", "utc"] = "offset"  # the declared lexical form; "utc": local in UTC


class MeasureRead(Frozen):
    """A resolved request: the measure, its dimension, every segment (caller, then mandatory) and the filters."""

    measure: Measure
    dimension: Dimension | None
    conditions: tuple[Condition, ...]
    filters: tuple[PathFilter, ...] = ()
    time_window: TimeWindow | None = None
    as_of_predicate: str | None = None
    segment_logic: SegmentLogic = "AND"  # how the caller's segments combine; mandatory ones are always AND-ed
    segment_group: int = 0
    excluded: tuple[int, ...] = ()  # caller segments with polarity exclude: AND-ed as NOT EXISTS
    # One level of bracketed groups (logic, condition indices), combined with the other segments by segment_logic.
    segment_groups: tuple[tuple[SegmentLogic, tuple[int, ...]], ...] = ()
    member_class: str | None = None


class MeasureSpec(Frozen):
    """The registered shape a measure read must have, derived from the catalog and source policy only."""

    measure: Measure
    dimension: Dimension | None
    datatypes: tuple[str, ...]
    key_iri_valued: bool
    key_datatype: str | None
    max_groups: int
    segments: int = 0
    multi_valued_dimension: bool = False
    segment_text: str = ""  # the requested segments as rendered; the guard binds query content to it
    anchor: tuple[int, ...] = ()  # the conditions rendered as the leading anchor subquery: one, or an OR group's UNION
    anchor_text: str = ""  # that anchor as rendered (no side prefix); the guard binds the query's anchor to it
    flat: bool = False  # the flat form (measure_compiler.is_flat): segments inline, the class last, no EXISTS
    simple: bool = False  # the simple form (measure_compiler.is_simple): the flat pattern, answer cells only, no hints
    path_filters: tuple[PathFilter, ...] = ()
    time_window: TimeWindow | None = None
    as_of_predicate: str | None = None  # an as-of metric's snapshot date: one as-of point per read
    segment_logic: SegmentLogic = "AND"
    segment_group: int = 0
    excluded: tuple[int, ...] = ()
    counts: tuple[int, ...] = ()  # the count-threshold conditions: an OPTIONAL helper and a FILTER unit each
    segment_groups: tuple[tuple[SegmentLogic, tuple[int, ...]], ...] = ()
    member_class: str | None = None
    significant_digits: int | None = None  # the source's declared precision: exact values beyond it refuse


class MeasureCompiled(Frozen):
    """A guarded measure query with its registered shape and trusted source."""

    status: Literal["ok"] = "ok"
    profile: str = MEASURE_PROFILE_VERSION
    spec: MeasureSpec
    conditions: tuple[Condition, ...]
    source_id: str
    query: str
    source: Source


class MeasureCell(Frozen):
    """One result cell; measure reads may legitimately return unbound cells."""

    kind: Literal["iri", "literal", "blank", "unbound"]
    value: str | None = None
    datatype: str | None = None  # an engine literal's datatype; None if not recorded


class MeasureRows(Frozen):
    """A bounded observation of one measure statement."""

    columns: tuple[str, ...]
    rows: tuple[tuple[MeasureCell, ...], ...]


class MalformedRefused(Refused):
    """A result that breaks the registered shape's contract: status malformed."""

    status: Literal["malformed"] = "malformed"  # type: ignore[assignment]


PUBLIC_CODES = {  # the SQL public code for each condition that was a pending decision
    "PD-B1": "final_query_shape",
    "PD-B4": "malformed_result",
    "PD-B6": "engine_error",
    "QD-1": "missing_declaration",
    "QD-2": "time_not_queryable",
    "QD-3": "undeclared_calendar",
}


class PendingDecision(AdmissionError):
    """A refusal whose condition was a pending decision; it carries SQL's public code for it."""

    def __init__(self, stage: str, pending: str, message: str) -> None:
        """Construct the refusal with the public code; the decision identifier stays internal (self.pending)."""
        super().__init__(stage, PUBLIC_CODES[pending], message)
        self.pending = pending


class DefinitionRefused(Refused):
    """A refused definition with the JSON pointer of the offending element and the admission rule."""

    path: str
    rule: str


class DefinitionRefusal(AdmissionError):
    """An admission error located in an authored definition."""

    def __init__(self, error: AdmissionError, path: str, rule: str) -> None:
        """Keep the error's stage, code and message; add where it is and which rule refused it."""
        payload = error.payload
        super().__init__(payload.stage, payload.code, payload.message)
        self.payload = DefinitionRefused(
            stage=payload.stage, code=payload.code, message=payload.message, path=path, rule=rule
        )


class PositionedRefused(DefinitionRefused):
    """A refused text body, with the 1-based line and column of the offending token."""

    line: int
    column: int


class PositionedRefusal(DefinitionRefusal):
    """An admission error at a position in an authored text body."""

    def __init__(self, error: AdmissionError, path: str, rule: str, line: int, column: int) -> None:
        """Keep the error's stage, code and message; add its location, rule and position."""
        super().__init__(error, path, rule)
        payload = error.payload
        self.payload = PositionedRefused(
            stage=payload.stage,
            code=payload.code,
            message=payload.message,
            path=path,
            rule=rule,
            line=line,
            column=column,
        )


def pointer(*parts: str) -> str:
    """An RFC 6901 JSON pointer."""
    return "".join("/" + part.replace("~", "~0").replace("/", "~1") for part in parts)


@contextmanager
def located(path: str, rule: str) -> Iterator[None]:
    """Locate an admission error raised inside; the innermost location wins."""
    try:
        yield
    except DefinitionRefusal:
        raise
    except AdmissionError as error:
        raise DefinitionRefusal(error, path, rule) from error


class ResultTooLarge(Exception):
    """The engine result passed the byte bound while it was read."""


class MalformedResult(PendingDecision):
    """An engine result that breaks the registered shape's contract."""

    def __init__(self, message: str) -> None:
        """Construct the typed malformed outcome at the execution stage."""
        super().__init__("execution", "PD-B4", message)
        self.payload = MalformedRefused(stage="execution", code=PUBLIC_CODES["PD-B4"], message=message)
