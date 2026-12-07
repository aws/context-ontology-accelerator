# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Data types for the Tier 1 metric catalog, parameterized metrics and the composer."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, TypedDict

import structlog
from coa_common import fragment_contract as contract
from coa_common.segment_options import SegmentOptionError, exclusion_allowed, segment_logic

logger = structlog.get_logger(__name__)

DEFAULT_MAX_CONDITIONS = 8  # segment conditions per call: the default resource limit


class ParamType(StrEnum):
    """The type of a metric parameter."""

    NUMBER = "number"
    ENUM = "enum"
    TIME_WINDOW = "time_window"
    ENTITY = "entity"


class Agg(StrEnum):
    """A measure's aggregation."""

    COUNT = "count"
    SUM = "sum"
    AVG = "avg"
    MIN = "min"
    MAX = "max"


class Op(StrEnum):
    """A filter comparison operator (dialect-agnostic; rendered per backend)."""

    EQ = "eq"
    NE = "ne"
    GT = "gt"
    LT = "lt"
    GTE = "gte"
    LTE = "lte"


class Relationship(StrEnum):
    """A join's cardinality from the anchor member's side.

    ``ONE_TO_MANY`` fans rows out and double-counts SUM/AVG, so the composer refuses it; unknown is assumed fanning.
    """

    ONE_TO_ONE = "one_to_one"
    MANY_TO_ONE = "many_to_one"
    ONE_TO_MANY = "one_to_many"


class Read(StrEnum):
    """What a no-measure request returns."""

    MEMBERS = "members"
    COUNT = "count"


class Polarity(StrEnum):
    """Whether a condition includes or excludes its members ("but not")."""

    INCLUDE = "include"
    EXCLUDE = "exclude"


class RefusalReason(StrEnum):
    """Why the composer declined to build a query."""

    UNDECLARED_FIELD = "undeclared_field"
    OUT_OF_BOUNDS = "out_of_bounds"
    NOT_IN_ENUM = "not_in_enum"
    UNBOUND_PARAMETER = "unbound_parameter"
    UNKNOWN_DIMENSION = "unknown_dimension"
    UNKNOWN_MEASURE = "unknown_measure"
    FAN_OUT_RISK = "fan_out_risk"
    BAD_DEFINITION = "bad_definition"
    BINDING_CONFLICT = "binding_conflict"
    INVALID_TYPE = "invalid_type"
    INVALID_SHAPE = "invalid_shape"
    INCOMPATIBLE_MEMBER = "incompatible_member"
    UNSUPPORTED_COMPOSITION = "unsupported_composition"
    UNKNOWN_PRESET = "unknown_preset"
    # Metric reads over datasets (``measure_sql``); spelled as the metric-read codes.
    UNKNOWN_METRIC = "unknown_metric"
    WRONG_KIND = "wrong_kind"
    UNSUPPORTED_FEATURE = "unsupported_feature"
    UNSUPPORTED_KIND = "unsupported_kind"  # a source dialect the metric-read compiler does not render
    INVALID_IRI = "invalid_iri"
    FAN_OUT_REFUSED = "fan_out_refused"
    INEXACT_MEASURE_TYPE = "inexact_measure_type"
    UNDECLARED_DIMENSION = "undeclared_dimension"
    UNREACHABLE_DIMENSION = "unreachable_dimension"
    AMBIGUOUS_JOIN_PATH = "ambiguous_join_path"
    UNDECLARED_FILTER = "undeclared_filter"
    MISSING_DECLARATION = "missing_declaration"
    GUARD_DENIED = "guard_denied"  # the SQL firewall refused the compiled statement; terminal
    FINAL_QUERY_SHAPE = "final_query_shape"  # not a registered measure shape
    # Execution-stage refusals: decided from the one statement's result cells.
    ROW_LIMIT = "row_limit"
    FAN_OUT_DETECTED = "fan_out_detected"
    INCOMPLETE_DIMENSION = "incomplete_dimension"
    MALFORMED_RESULT = "malformed_result"
    INVALID_TIME_RANGE = "invalid_time_range"
    TIME_NOT_QUERYABLE = "time_not_queryable"
    UNDECLARED_CALENDAR = "undeclared_calendar"
    GRAIN_MISMATCH = "grain_mismatch"
    TIMEOUT = "timeout"  # the one submitted statement missed its deadline; terminal, not an engine failure
    DEADLINE_EXHAUSTED = "deadline_exhausted"  # the call's budget ran out before submission: 0 executions
    ENGINE_ERROR = "engine_error"
    # the engine refused to read the source's Glue database or Lake Formation tables for the metric API's role
    SOURCE_ACCESS_DENIED = "source_access_denied"


@dataclass(frozen=True)
class MetricParameter:
    """A typed, bounded slot a caller may fill."""

    name: str
    type: ParamType
    default: object | None = None
    minimum: float | None = None
    maximum: float | None = None
    allowed_values: tuple[str, ...] = ()
    # ENTITY only: the A-Box class whose values fill it, so a bare value ("jazz") binds by its class.
    entity_class: str = ""
    # An ENTITY value that must be an absolute IRI (a graph identity), checked at binding.
    iri: bool = False
    # A bare denial ("doesn't use Netflix") denies every level, so the excluded condition omits this
    # cutoff's filter. Off when the default is the meaning ("not big spenders" keeps total > 100).
    omit_when_negated: bool = False

    @property
    def value_class(self) -> str:
        """The class of the values a question names to fill this slot, or "" when none does.

        An ENTITY's ``entity_class``; an ENUM target (``s.target = :app``) declares none, so its class is its name.
        """
        if self.type is ParamType.ENTITY:
            return self.entity_class
        if self.type is ParamType.ENUM:
            return self.entity_class or self.name
        return ""


@dataclass(frozen=True)
class JoinOn:
    """One equality in a join condition: ``left`` column = ``right`` column."""

    left: str
    right: str


@dataclass(frozen=True)
class Join:
    """An aliased join; ``relationship`` defaults to fan-out, so an undeclared join is unsafe for SUM/AVG."""

    table: str
    alias: str
    on: tuple[JoinOn, ...]
    relationship: Relationship = Relationship.ONE_TO_MANY


@dataclass(frozen=True)
class Filter:
    """``column`` ``op`` exactly one of ``param``/``value``; never raw SQL, which keeps it injection-safe."""

    column: str
    op: Op
    param: str | None = None
    value: object | None = None


@dataclass(frozen=True)
class MetricMeasure:
    """A typed aggregation over the member body."""

    name: str
    agg: Agg
    joins: tuple[Join, ...] = ()
    column: str = ""  # for sum/avg/min/max; ignored for count
    parameters: dict[str, MetricParameter] = field(default_factory=dict)
    filters: tuple[Filter, ...] = ()  # scope the aggregate (rendered as agg(CASE WHEN ... THEN x END))


@dataclass(frozen=True)
class MemberSpace:
    """The member table, key and member-level dimensions a family of metrics shares."""

    source_table: str
    member_key: str  # e.g. "m.id"; alias before the dot, member column after
    dimensions: dict[str, str] = field(default_factory=dict)  # name -> column
    # Dimensions on a joined table -> the Join their filter goes through (member-level ones are absent).
    dimension_joins: dict[str, Join] = field(default_factory=dict)
    # The customer's member nouns ("subscribers"), read as subjects besides the generic ones.
    subject: tuple[str, ...] = ()
    # Dimensions taking numeric ranges ("under 25"); a range naming no dimension ("over 40") declines.
    numeric: tuple[str, ...] = ()

    @property
    def alias(self) -> str:
        """The source-table alias, taken from the part of ``member_key`` before the dot."""
        return self.member_key.split(".", 1)[0]

    @property
    def member_column(self) -> str:
        """The member column, taken from the part of ``member_key`` after the dot."""
        return self.member_key.split(".", 1)[1] if "." in self.member_key else self.member_key


@dataclass(frozen=True)
class FragmentMetric:
    """A metric body within a :class:`MemberSpace`: typed joins and filters the composer renders."""

    name: str
    joins: tuple[Join, ...] = ()
    filters: tuple[Filter, ...] = ()
    parameters: dict[str, MetricParameter] = field(default_factory=dict)
    presets: dict[str, dict[str, object]] = field(default_factory=dict)
    measures: dict[str, MetricMeasure] = field(default_factory=dict)


def _param(p: contract.MetricParameter) -> MetricParameter:
    return MetricParameter(
        name=p.name,
        type=ParamType(p.type),
        default=p.default,
        minimum=p.minimum,
        maximum=p.maximum,
        allowed_values=tuple(p.allowed_values or ()),
        entity_class=p.entity_class,
        omit_when_negated=p.omit_when_negated,
    )


def _join(j: contract.Join) -> Join:
    return Join(
        table=j.table,
        alias=j.alias,
        on=tuple(JoinOn(left=o.left, right=o.right) for o in j.on),
        relationship=Relationship(j.relationship),
    )


def _filters(filters: list[contract.Filter]) -> tuple[Filter, ...]:
    return tuple(Filter(column=f.column, op=Op(f.op), param=f.param, value=f.value) for f in filters)


def member_space_from_spec(source_table: str, spec: contract.FragmentSpec) -> MemberSpace:
    """Assemble the :class:`MemberSpace` from the stored source table + fragment (it has no record of its own)."""
    return MemberSpace(
        source_table=source_table,
        member_key=spec.member_key,
        dimensions=dict(spec.dimensions),
        dimension_joins={name: _join(j) for name, j in spec.dimension_joins.items()},
        subject=tuple(spec.subject),
        numeric=tuple(spec.numeric),
    )


def fragment_from_spec(name: str, spec: contract.FragmentSpec) -> FragmentMetric:
    """Build the compute ``FragmentMetric`` (dicts keyed by name, real enums) from the stored ``FragmentSpec``."""
    return FragmentMetric(
        name=name,
        joins=tuple(_join(j) for j in spec.joins),
        filters=_filters(spec.filters),
        parameters={p.name: _param(p) for p in spec.parameters},
        presets=dict(spec.presets),
        measures={
            m.name: MetricMeasure(
                name=m.name,
                agg=Agg(m.agg),
                joins=tuple(_join(j) for j in m.joins),
                column=m.column,
                parameters={p.name: _param(p) for p in m.parameters},
                filters=_filters(m.filters),
            )
            for m in spec.measures
        },
    )


def fragment_from_json(
    name: str, source_table: str, raw: str | Mapping[str, Any]
) -> tuple[MemberSpace, FragmentMetric] | None:
    """Parse a stored FragmentSpec (JSON or storage dict) into (space, metric), or None (a ValueError) to skip it."""
    if not raw:
        return None
    try:
        spec = (
            contract.FragmentSpec.from_json(raw) if isinstance(raw, str) else contract.FragmentSpec.from_dict(dict(raw))
        )
        if not spec.member_key:
            return None
        return member_space_from_spec(source_table, spec), fragment_from_spec(name, spec)
    except ValueError as e:
        logger.warning("fragment_spec_parse_failed", name=name, error=type(e).__name__)
        return None


@dataclass(frozen=True)
class Condition:
    """One metric with the values a caller supplied, and its polarity."""

    metric: FragmentMetric
    params: dict[str, object] = field(default_factory=dict)
    polarity: Polarity = Polarity.INCLUDE


@dataclass(frozen=True)
class ConditionGroup:
    """One bracketed group of a resolved call: its own ``logic`` over its conditions."""

    logic: str
    conditions: tuple[Condition, ...]


@dataclass(frozen=True)
class ResolvedCall:
    """One or more conditions over a shared :class:`MemberSpace`, plus what to return."""

    space: MemberSpace
    conditions: tuple[Condition, ...]
    read: Read = Read.MEMBERS
    measure: str | None = None
    measure_params: dict[str, object] = field(default_factory=dict)
    group_by: str | None = None
    logic: str = "AND"  # the conditions as one flat group: every one (AND) or any one (OR)
    max_conditions: int = DEFAULT_MAX_CONDITIONS  # the cap compose() enforces on every path
    # The matcher mode that shaped the call ("spacy", "llm"), for the Tier-1 trace.
    matched_by: str = ""
    # Bracketed groups, each one item of ``logic`` beside the conditions; out of the repr, so a flat call shows none.
    groups: tuple[ConditionGroup, ...] = field(default=(), repr=False)

    def every_condition(self) -> tuple[Condition, ...]:
        """The call's conditions, then each group's."""
        return (*self.conditions, *(c for g in self.groups for c in g.conditions))


@dataclass(frozen=True)
class ComposeOk:
    """A successfully built query."""

    sql: str


class ResultTruncatedError(Exception):
    """The executor stopped at its row cap with rows left, so the result is not the whole answer (``row_limit``)."""


@dataclass(frozen=True)
class ComposeRefusal:
    """A declined composition and why."""

    reason: RefusalReason
    detail: str


ComposeResult = ComposeOk | ComposeRefusal


class MeasureAgg(StrEnum):
    """The six aggregates a metric may declare.

    ``COUNT`` counts facts (``COUNT(DISTINCT <fact key>)``), ``COUNT_DISTINCT`` a field's values; never members.
    """

    COUNT = "count"
    COUNT_DISTINCT = "count_distinct"
    SUM = "sum"
    AVG = "avg"
    MIN = "min"
    MAX = "max"


INEXACT_DATATYPES = frozenset({"double", "float", "real"})


@dataclass(frozen=True)
class DatasetField:
    """A column of a dataset and what a read may do with it."""

    name: str
    datatype: str
    scale: int | None = None
    dimension: bool = False
    multi_valued: bool = False
    filterable: bool = False
    is_time: bool = False
    # A time field: its allowed grains (DAY..YEAR) and default grain. ``dateTimeStamp`` values carry a
    # UTC offset; ``dateTime`` values do not, and are queryable by time only with a stored_timezone.
    grains: tuple[str, ...] = ()
    default_grain: str | None = None
    stored_timezone: str | None = None
    allowed_values: tuple[object, ...] = ()  # the values a filter may take; () is any


@dataclass(frozen=True)
class Dataset:
    """A table with a declared fact identity (``primary_key``) and typed fields."""

    name: str
    table: str
    primary_key: tuple[str, ...]
    fields: dict[str, DatasetField] = field(default_factory=dict)
    dialect: str = "POSTGRESQL"  # the registered source's SQL dialect


@dataclass(frozen=True)
class DatasetRelationship:
    """A declared join from the many side (``from_dataset``) to the one side.

    ``cardinality`` None means undeclared, which fails closed as one-to-many.
    """

    name: str
    from_dataset: str
    to_dataset: str
    from_columns: tuple[str, ...]
    to_columns: tuple[str, ...]
    cardinality: Relationship | None = Relationship.MANY_TO_ONE


@dataclass(frozen=True)
class MeasureEntity:
    """The member a read is about: a dataset and its key column, and the entity's own dimensions."""

    name: str
    dataset: str
    key: str
    dimensions: tuple[str, ...] = ()  # dataset.field references (governed entity dimensions)


@dataclass(frozen=True)
class SegmentDefinition:
    """A typed predicate over one dataset; with ``entity`` set it selects members as an EXISTS on the entity key.

    With ``entity`` None it only filters its dataset's rows, as a mandatory filter; no ``filters`` means "has a row".
    """

    name: str
    dataset: str
    entity: str | None = None
    filters: tuple[Filter, ...] = ()
    parameters: dict[str, MetricParameter] = field(default_factory=dict)
    presets: dict[str, dict[str, object]] = field(default_factory=dict)


@dataclass(frozen=True)
class MandatoryFilter:
    """A segment a metric always applies, with its values fixed by the definition."""

    segment: str
    values: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class MetricDefinitionRead:
    """A metric over its base dataset: one aggregate of one field (none for COUNT)."""

    name: str
    dataset: str
    agg: MeasureAgg
    field: str | None = None
    filters: tuple[MandatoryFilter, ...] = ()
    allowed_dimensions: tuple[str, ...] = ()
    scale: int | None = None
    grain: str = "FACT"
    allowed_filters: tuple[str, ...] = ()  # query-time filter fields, besides those declared filterable
    time_dimension: str | None = None  # dataset.field of a declared time field
    timezone: str | None = None  # IANA zone for ranges and grain truncation
    time_semantics: str | None = None  # EVENT or AS_OF
    default_time_grain: str | None = None


@dataclass(frozen=True)
class MeasureCatalog:
    """Everything a metric read compiles against, from one namespace and one source."""

    entities: dict[str, MeasureEntity]
    datasets: dict[str, Dataset]
    relationships: tuple[DatasetRelationship, ...]
    segments: dict[str, SegmentDefinition]
    metrics: dict[str, MetricDefinitionRead]
    max_groups: int = 1000
    max_segments: int = DEFAULT_MAX_CONDITIONS  # segment conditions per read: a server-owned resource limit
    allow_exclusion: bool = field(default_factory=lambda: exclusion_enabled())  # the single exclusion flag
    serves_segment_groups: bool = False  # on once tier1's compiler serves segmentGroups


@dataclass(frozen=True)
class BoundSegment:
    """A segment occurrence with its values bound (preset, caller, defaults); ``exclude`` inverts it."""

    segment: str
    params: dict[str, object] = field(default_factory=dict)
    exclude: bool = False


def exclusion_enabled() -> bool:
    """The single exclusion flag, read by the one shared parser: exclusion is served unless it is off."""
    return exclusion_allowed()


def segment_logic_refusal(logic: object, name: str = "segmentLogic") -> ComposeRefusal | None:
    """By the shared reading: null is AND, a non-string invalid_type, another string not_in_enum."""
    try:
        segment_logic(logic)
    except SegmentOptionError as error:
        return ComposeRefusal(RefusalReason(error.code), f"{name} {error.code}: must be AND or OR, got {logic!r}")
    return None


def segment_limits_refusal(
    count: int, excluded: int, *, max_conditions: int, allow_exclusion: bool | None = None
) -> ComposeRefusal | None:
    """The one enforcement point, on every path: the condition cap and the exclusion flag.

    The cap counts conditions as submitted, duplicates included; each path keeps its own further rules.
    """
    if count > max_conditions:
        return ComposeRefusal(
            RefusalReason.UNSUPPORTED_COMPOSITION, f"{count} conditions; a call takes at most {max_conditions}"
        )
    allowed = exclusion_enabled() if allow_exclusion is None else allow_exclusion
    if excluded and not allowed:
        return ComposeRefusal(RefusalReason.UNSUPPORTED_FEATURE, "segment exclusion is turned off")
    return None


@dataclass(frozen=True)
class QueryFilter:
    """A caller's query-time predicate on a declared filterable field: ``field op`` each of ``values``."""

    field: str
    op: Op
    values: tuple[object, ...]


@dataclass(frozen=True)
class TimeRange:
    """A caller's time range: absolute local dates [start, end), or a relative period at a reference instant."""

    start: str | None = None
    end: str | None = None
    period: str | None = None
    base_period: str | None = None
    reference: str | None = None
    calendar: str | None = None


MEMBER_COUNT = "member_count"


@dataclass(frozen=True)
class SegmentGroup:
    """One bracketed group of a structured call: its own ``logic`` over its segments."""

    logic: str
    segments: tuple[BoundSegment, ...]


@dataclass(frozen=True)
class MetricRead:
    """One metric (or the built-in ``member_count``) for an entity, 0 to max_segments segments, 0-1 dimension.

    ``segment_logic`` (AND/OR) combines the items: each of ``segments`` and each one-level ``segment_groups`` entry.
    """

    entity: str
    metric: str
    segments: tuple[BoundSegment, ...] = ()
    segment_logic: str = "AND"
    group_by: str | None = None
    filters: tuple[QueryFilter, ...] = ()
    time_range: TimeRange | None = None
    group_grain: str | None = None
    segment_groups: tuple[SegmentGroup, ...] = ()


class MetricSeedItem(TypedDict, total=False):
    """Expected shape of a metric seed data entry."""

    metric_id: str  # required
    name: str  # required
    display_name: str
    description: str
    sql_template: str
    dimensions: list[str]
    synonyms: list[str]
    namespace: str
    data_source_id: str
    columns: list[str]
    source_table: str
    fragment: FragmentMetric | None
    member_space: MemberSpace | None


@dataclass
class MetricDefinition:
    """A single metric definition from the metric catalog."""

    metric_id: str
    name: str
    display_name: str = ""
    description: str = ""
    sql_template: str = ""
    dimensions: list[str] = field(default_factory=list)
    synonyms: list[str] = field(default_factory=list)
    namespace: str = ""
    data_source_id: str = ""
    columns: list[str] = field(default_factory=list)
    source_table: str = ""
    # Both None for a full-statement (sql_template) metric.
    fragment: FragmentMetric | None = None
    member_space: MemberSpace | None = None

    @property
    def compact_summary(self) -> dict[str, Any]:
        """Return a compact summary for Tier 3 context."""
        return {
            "metric_id": self.metric_id,
            "name": self.name,
            "display_name": self.display_name or self.name,
            "description": self.description,
            "dimensions": self.dimensions,
        }


@dataclass
class MetricMatch:
    """Result of a metric resolution attempt."""

    found: bool
    metric_id: str = ""
    metric_name: str = ""
    sql_template: str = ""
    dimensions: list[str] = field(default_factory=list)
    data_source_id: str = ""
    columns: list[str] = field(default_factory=list)
    # So a declined match still hands Tier 2 the governed meaning, which the formula alone lacks.
    description: str = ""
    match_source: str = ""  # "name", "synonym", "fuzzy" or "fragment"
    match_count: int = 0  # distinct metrics matched
    match_confidence: float = 1.0  # 1.0 for exact name/synonym; <1.0 for fuzzy near-miss
    matched_text: str = ""  # the name/synonym span the query matched on
    residual: str = ""  # question words left over after the matched span + stop-words


GRAPH_MATCH_SOURCE = "graph"
"""``DeclinedMetricContext.match_source`` of a graph Tier 1 decline: its definitions are SPARQL segments, not SQL."""


@dataclass(frozen=True)
class DeclinedMetricContext:
    """The governed definition Tier-1 matched but declined to execute.

    Forwarded as authoritative context, not an answer, so Tier 2 extends it instead of reinventing it.
    """

    metric_id: str
    metric_name: str
    sql_template: str
    unhandled_qualifier: str
    description: str = ""
    dimensions: tuple[str, ...] = ()
    # The formula's source (or empty), so Tier 2 can tell whether it fits the source it resolves.
    data_source_id: str = ""
    match_source: str = ""

    @classmethod
    def from_match(cls, match: MetricMatch, unhandled_qualifier: str) -> DeclinedMetricContext:
        """Build the carrier from the match the gate just declined."""
        return cls(
            metric_id=match.metric_id,
            metric_name=match.metric_name,
            sql_template=match.sql_template,
            unhandled_qualifier=unhandled_qualifier,
            description=match.description,
            dimensions=tuple(match.dimensions),
            data_source_id=match.data_source_id,
            match_source=match.match_source,
        )

    @property
    def prompt_block(self) -> str:
        """Render the definition as a Tier-2 block: "extend this", never "use this answer".

        ``""`` without a formula: a header over a blank definition invites inventing one.
        """
        if not self.sql_template.strip():
            return ""
        if self.match_source == "fragment":
            return f"GOVERNED METRIC DEFINITIONS\n{self.sql_template}"
        if self.match_source == GRAPH_MATCH_SOURCE:
            return self._graph_block()
        lines = [f"Metric name: {self.metric_name}", f"Definition SQL: {self.sql_template}"]
        if self.description:
            lines.append(f"Definition meaning: {self.description}")
        if self.dimensions:
            lines.append(f"Declared dimensions: {', '.join(self.dimensions)}")
        return "\n".join(lines)

    def _graph_block(self) -> str:
        """The governed graph segments graph Tier 1 recognised before declining the question.

        Only the authored definitions: the decline reason can quote the question, which reaches the model only as
        guardContent, so it is left out of the prompt text.
        """
        return "\n".join(
            [
                "GOVERNED GRAPH SEGMENT DEFINITIONS (authored, authoritative).",
                "Graph Tier 1 recognised these segments in the question but could not bind it to one",
                "EvaluateMetrics call, so the question needs a query the segments alone do not express.",
                "",
                self.sql_template,
                "",
                "Where the question uses one of these segments, use its pattern, its comparison and its",
                "parameter meaning rather than composing a different one.",
            ]
        )
