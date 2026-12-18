# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compile a metric read to one fact-grain SQL statement. Pure logic: no I/O.

FROM the base dataset, joins only along declared many->one relationships, and each segment is one EXISTS
correlated on the entity key, so no segment multiplies the fact rows. The row count and distinct-fact count
are projected so the decoder can detect a duplicate the declarations missed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from decimal import Decimal
from zoneinfo import ZoneInfo

from coa_common.governed_model.aggregates import TABLE, Aggregate

from coa_serve.tier1.composer.sql.composer import (
    MAX_DECIMAL_PRECISION,
    bind_filter_value,
    comparison,
    render_literal,
    render_predicate,
    too_many_digits,
    too_many_fraction_digits,
)
from coa_serve.tier1.measure_dialect import (
    DIALECTS,
    NUMERIC_DATATYPES,
    SqlDialect,
    dialect_of,
    reserved_identifier,
    same_dialect,
    typed_literal,
)
from coa_serve.tier1.measure_time import GRAIN_FORMATS, ResolvedRange, resolve, wall_bound, zone
from coa_serve.tier1.metric_types import (
    INEXACT_DATATYPES,
    MEMBER_COUNT,
    BoundSegment,
    ComposeRefusal,
    Dataset,
    DatasetField,
    DatasetRelationship,
    Filter,
    MandatoryFilter,
    MeasureAgg,
    MeasureCatalog,
    MeasureEntity,
    MetricDefinitionRead,
    MetricRead,
    Op,
    QueryFilter,
    RefusalReason,
    Relationship,
    SegmentDefinition,
    segment_limits_refusal,
    segment_logic_refusal,
)

FACT_ALIAS = "f"
DERIVED_KEY = "coa_time_key"  # a time key projected as a column, for engines whose GROUPING() takes columns only


@dataclass(frozen=True)
class CompiledRead:
    """The one statement for a read, plus what the decoder needs to read its cells."""

    sql: str
    agg: MeasureAgg | None
    grouped: bool
    max_groups: int
    scale: int | None = None
    overlap: bool = False  # grouped by a declared multi-valued dimension: groups may share members
    grain: str | None = None  # the time grain a time-grouped read truncates to
    resolved_range: tuple[str, str] | None = None  # the time range as local ISO instants
    as_of: bool = False  # an AS_OF metric read at its single latest snapshot date
    dialect: str = "POSTGRESQL"  # the SQL dialect the statement is rendered in


def _refuse(reason: RefusalReason, detail: str) -> ComposeRefusal:
    return ComposeRefusal(reason, detail)


def _split(ref: str) -> tuple[str, str]:
    dataset, _, column = ref.partition(".")
    return dataset, column


def _forward(catalog: MeasureCatalog, dataset: str) -> list[DatasetRelationship]:
    """Declared many->one steps out of ``dataset``; an undeclared cardinality is not one."""
    return [
        r
        for r in catalog.relationships
        if r.from_dataset == dataset and r.cardinality in (Relationship.MANY_TO_ONE, Relationship.ONE_TO_ONE)
    ]


def _paths(catalog: MeasureCatalog, start: str, goal: str) -> list[tuple[DatasetRelationship, ...]]:
    """Every simple many->one path from ``start`` to ``goal``, up to a fixed depth."""
    found: list[tuple[DatasetRelationship, ...]] = []
    frontier: list[tuple[DatasetRelationship, ...]] = [()]
    for _ in range(len(catalog.datasets)):  # a simple path visits each dataset at most once
        extended = [
            (*path, rel) for path in frontier for rel in _forward(catalog, path[-1].to_dataset if path else start)
        ]
        simple = [p for p in extended if p[-1].to_dataset not in {start, *(r.to_dataset for r in p[:-1])}]
        found += [p for p in simple if p[-1].to_dataset == goal]
        frontier = [p for p in simple if p[-1].to_dataset != goal]
    return found


def _connected(catalog: MeasureCatalog, start: str, goal: str) -> bool:
    """Whether any declared relationship, in either direction, links the two datasets."""
    seen, todo = {start}, [start]
    while todo:
        node = todo.pop()
        for r in catalog.relationships:
            ends = {r.from_dataset, r.to_dataset}
            if node in ends:
                other = (ends - {node}) or {node}
                for nxt in other - seen:
                    seen.add(nxt)
                    todo.append(nxt)
    return goal in seen


def _path_to(catalog: MeasureCatalog, base: str, target: str) -> tuple[DatasetRelationship, ...] | ComposeRefusal:
    """The single many->one path from the base dataset to ``target``, or why there is none."""
    if target == base:
        return ()
    paths = _paths(catalog, base, target)
    if len(paths) > 1:
        return _refuse(RefusalReason.AMBIGUOUS_JOIN_PATH, f"{len(paths)} declared paths from {base!r} to {target!r}")
    if paths:
        return paths[0]
    if _connected(catalog, base, target):
        return _refuse(RefusalReason.FAN_OUT_REFUSED, f"{target!r} is not many->one from {base!r}")
    return _refuse(RefusalReason.UNREACHABLE_DIMENSION, f"no declared relationship reaches {target!r}")


class _Joins:
    """The LEFT JOINs a read needs, one per dataset, in first-use order, aliased j0, j1, ..."""

    def __init__(self, catalog: MeasureCatalog, base: Dataset, dialect: SqlDialect) -> None:
        self._catalog = catalog
        self._base = base
        self.dialect = dialect
        self.aliases: dict[str, str] = {base.name: FACT_ALIAS}
        self.joined: list[tuple[str, str, str]] = []  # (table, alias, ON condition)
        self._keyed: tuple[str, str] | None = None  # (alias, time key) projected by a derived table

    def alias_for(self, dataset: str) -> str | ComposeRefusal:
        if dataset in self.aliases:
            return self.aliases[dataset]
        path = _path_to(self._catalog, self._base.name, dataset)
        if isinstance(path, ComposeRefusal):
            return path
        mixed = same_dialect(self._base, self._catalog.datasets[dataset])
        if mixed is not None:
            return mixed
        for rel in path:
            if rel.to_dataset not in self.aliases:
                self._add(rel)
        return self.aliases[dataset]

    def child_alias_for(self, dataset: str) -> str | ComposeRefusal:
        """A child dataset joined from the base; only member counts use it, as COUNT(DISTINCT) cannot fan out."""
        if dataset in self.aliases:
            return self.aliases[dataset]
        rels = [
            r
            for r in self._catalog.relationships
            if r.from_dataset == dataset and r.to_dataset == self._base.name and r.cardinality is not None
        ]
        if len(rels) != 1:
            return self.alias_for(dataset)  # refuses with the forward-path reason
        mixed = same_dialect(self._base, self._catalog.datasets[dataset])
        if mixed is not None:
            return mixed
        alias = f"j{len(self.joined)}"
        on = " AND ".join(
            f"{alias}.{frm} = {FACT_ALIAS}.{to}"
            for frm, to in zip(rels[0].from_columns, rels[0].to_columns, strict=True)
        )
        self.joined.append((self._catalog.datasets[dataset].table, alias, on))
        self.aliases[dataset] = alias
        return alias

    def _add(self, rel: DatasetRelationship) -> None:
        alias = f"j{len(self.joined)}"
        near = self.aliases[rel.from_dataset]
        on = " AND ".join(
            f"{alias}.{to} = {near}.{frm}" for frm, to in zip(rel.from_columns, rel.to_columns, strict=True)
        )
        self.joined.append((self._catalog.datasets[rel.to_dataset].table, alias, on))
        self.aliases[rel.to_dataset] = alias

    def group_column(self, alias: str, key: str) -> str:
        """The time key as GROUP BY sees it: the expression, or a column its dataset's derived table projects.

        The column form is for engines whose GROUPING() takes column references only (Trino).
        """
        if self.dialect.grouping_by_expression:
            return key
        self._keyed = (alias, key)
        return f"{alias}.{DERIVED_KEY}"

    def _source(self, table: str, alias: str) -> str:
        if self._keyed is None or self._keyed[0] != alias:
            return f"{table} {alias}"
        return f"(SELECT {alias}.*, {self._keyed[1]} AS {DERIVED_KEY} FROM {table} {alias}) {alias}"

    def sources(self) -> list[str]:
        """The FROM clause and the LEFT JOINs."""
        base = f"FROM {self._source(self._base.table, FACT_ALIAS)}"
        return [base, *(f"LEFT JOIN {self._source(t, a)} ON {on}" for t, a, on in self.joined)]


def aggregate_row(agg: MeasureAgg) -> Aggregate:
    """The aggregate table's row for a metric's aggregate."""
    return TABLE[agg.name]


def value_cell(row: Aggregate) -> str:
    """The cell holding a summed or single aggregated value."""
    return "sum_value" if row.summed else f"{row.name.lower()}_value"


def aggregate_refusal(row: Aggregate, datatype: str | None, field: str | None) -> ComposeRefusal | None:
    """An inexact aggregate, or arithmetic over an inexact type, is never answered as exact."""
    if not row.exact:
        return _refuse(RefusalReason.INEXACT_MEASURE_TYPE, f"{row.name.lower()} is approximate")
    if row.arithmetic and datatype in INEXACT_DATATYPES:
        return _refuse(RefusalReason.INEXACT_MEASURE_TYPE, f"{row.name.lower()} over {datatype} {field!r}")
    return None


def _measure_field(metric: MetricDefinitionRead, base: Dataset) -> DatasetField | None | ComposeRefusal:
    """The aggregated field, which must sit on the base dataset; None for an aggregate that counts facts."""
    row = aggregate_row(metric.agg)
    if row.counts_facts:
        return None
    if metric.field is None:
        return _refuse(RefusalReason.BAD_DEFINITION, f"{metric.name!r} needs a field for {metric.agg}")
    dataset, column = _split(metric.field)
    if dataset != base.name:
        return _refuse(RefusalReason.FAN_OUT_REFUSED, f"{metric.field!r} is not on base dataset {base.name!r}")
    declared = base.fields.get(column)
    if declared is None:
        return _refuse(RefusalReason.BAD_DEFINITION, f"{base.name!r} declares no field {column!r}")
    return aggregate_refusal(row, declared.datatype, metric.field) or declared


def aggregate_cells(row: Aggregate, value: str, fact_key: str) -> str:
    """The cells one aggregate projects: its value with the counts the decoder checks it by."""
    facts = f"COUNT(DISTINCT {fact_key}) AS fact_count"
    if row.counts_facts:
        return facts
    if row.distinct:
        return f"COUNT(DISTINCT {value}) AS distinct_count, {facts}"
    if row.summed:
        head = "SUM" if row.ratio else row.trino.upper()
        return f"{head}({value}) AS sum_value, COUNT({value}) AS value_count, COUNT(*) AS row_count, {facts}"
    return f"{row.trino.upper()}({value}) AS {value_cell(row)}, COUNT(*) AS row_count, {facts}"


def _avg_scale(metric: MetricDefinitionRead, declared: DatasetField | None) -> int | None:
    if not aggregate_row(metric.agg).ratio:
        return None
    if metric.scale is not None:
        return metric.scale
    return None if declared is None or declared.scale is None else declared.scale + 6


def _entity_column(
    catalog: MeasureCatalog, dataset: str, entity: MeasureEntity, *, many_to_one: bool
) -> str | ComposeRefusal:
    """The column of ``dataset`` that holds the entity key.

    On the base dataset (``many_to_one``) the step to the entity must be a declared many->one
    relationship, or the facts could repeat per member. A segment's own dataset only
    needs a declared relationship, since an EXISTS cannot repeat rows.
    """
    if dataset == entity.dataset:
        return entity.key
    rels = [r for r in catalog.relationships if r.from_dataset == dataset and r.to_dataset == entity.dataset]
    if len(rels) > 1 or len(_paths(catalog, dataset, entity.dataset)) > 1:
        return _refuse(RefusalReason.AMBIGUOUS_JOIN_PATH, f"several declared paths from {dataset!r} to {entity.name!r}")
    if not rels or rels[0].to_columns != (entity.key,):
        # A matching column name is not a join: only a declared relationship reaches the entity.
        return _refuse(
            RefusalReason.UNREACHABLE_DIMENSION, f"{dataset!r} has no declared relationship to {entity.name!r}"
        )
    if many_to_one and rels[0].cardinality not in (Relationship.MANY_TO_ONE, Relationship.ONE_TO_ONE):
        return _refuse(RefusalReason.FAN_OUT_REFUSED, f"{rels[0].name!r} has no declared many->one cardinality")
    return rels[0].from_columns[0]


def _typed_term(
    segment: SegmentDefinition,
    f: Filter,
    params: dict[str, object],
    alias: str,
    catalog: MeasureCatalog,
    dialect: SqlDialect,
) -> str | ComposeRefusal:
    """A segment condition with a literal of its column's type."""
    value = bind_filter_value(segment.parameters, f, params)
    if isinstance(value, ComposeRefusal):
        return value
    _, column = _split(f.column)
    declared = catalog.datasets[segment.dataset].fields.get(column)
    literal = typed_literal(declared.datatype if declared else None, value, dialect)
    return literal if isinstance(literal, ComposeRefusal) else comparison(f"{alias}.{column}", f.op, literal)


def _list_term(
    segment: SegmentDefinition, f: Filter, alias: str, catalog: MeasureCatalog, dialect: SqlDialect
) -> str | ComposeRefusal:
    """A segment condition on a list of literals: any of them (EQ, IN) or none of them (NE, NOT IN)."""
    _, column = _split(f.column)
    declared = catalog.datasets[segment.dataset].fields.get(column)
    values = tuple(f.value) if isinstance(f.value, tuple) else ()
    if f.op not in _LIST_OPS or not values or declared is None:
        return _refuse(RefusalReason.BAD_DEFINITION, f"{segment.name!r} lists values for {f.op} on {f.column!r}")
    return _filter_term(f"{alias}.{column}", QueryFilter(f.column, f.op, values), declared, dialect)


def _stated(f: Filter, params: dict[str, object], operators: dict[str, str]) -> list[tuple[Filter, dict[str, object]]]:
    """A segment condition as the caller states its comparison: one condition per bound, ``between`` being two."""
    op = operators.get(f.param) if f.param else None
    if f.param is None or op is None:
        return [(f, params)]
    value = params[f.param]
    if op == "between" and isinstance(value, tuple):  # call_binding binds a stated between as (low, high)
        low, high = value
        bounds: tuple[tuple[Op, object], ...] = ((Op.GTE, low), (Op.LTE, high))
    else:
        bounds = ((Op(op), value),)
    return [(replace(f, op=o), params | {f.param: v}) for o, v in bounds]


def _segment_terms(
    segment: SegmentDefinition,
    params: dict[str, object],
    alias: str,
    catalog: MeasureCatalog,
    dialect: SqlDialect,
    operators: dict[str, str] | None = None,
) -> list[str] | ComposeRefusal:
    terms: list[str] = []
    for declared in segment.filters:
        for f, bound in _stated(declared, params, operators or {}):
            if isinstance(f.value, tuple):
                rendered = _list_term(segment, f, alias, catalog, dialect)
            elif dialect.typed_literals:
                rendered = _typed_term(segment, f, bound, alias, catalog, dialect)
            else:
                rendered = render_predicate(segment.parameters, f, bound, {segment.dataset: alias})
            if isinstance(rendered, ComposeRefusal):
                return rendered
            terms.append(rendered)
    return terms


@dataclass(frozen=True)
class _Occurrence:
    segment: SegmentDefinition
    params: dict[str, object]
    caller: bool = True  # a caller's segment, not a metric's mandatory filter
    exclude: bool = False  # NOT EXISTS: the members the segment does not select
    operators: dict[str, str] = field(default_factory=dict)  # parameter -> the caller's stated comparison


def _occurrences(
    read: MetricRead, catalog: MeasureCatalog, mandatory_filters: tuple[MandatoryFilter, ...], base: str
) -> list[_Occurrence] | ComposeRefusal:
    """Caller segments plus the mandatory filters on other datasets, in a canonical order."""
    found: list[_Occurrence] = []
    for bound in read.segments:
        seg = catalog.segments.get(bound.segment)
        if seg is None:
            return _refuse(RefusalReason.BAD_DEFINITION, f"no segment {bound.segment!r}")
        if seg.entity != read.entity:
            return _refuse(
                RefusalReason.INCOMPATIBLE_MEMBER, f"{seg.name!r} selects {seg.entity!r}, not {read.entity!r}"
            )
        found.append(_Occurrence(seg, dict(bound.params), exclude=bound.exclude, operators=bound.operators))
    for mandatory in mandatory_filters:
        seg = catalog.segments.get(mandatory.segment)
        if seg is None:
            return _refuse(RefusalReason.BAD_DEFINITION, f"mandatory filter on unknown {mandatory.segment!r}")
        if not _is_row_filter(seg, base):
            found.append(_Occurrence(seg, dict(mandatory.values), caller=False))
    return sorted(
        found,
        key=lambda o: (
            o.segment.name,
            [(k, repr(v), o.operators.get(k, "")) for k, v in sorted(o.params.items())],
            o.exclude,
        ),
    )


def _exists_terms(
    occurrences: list[_Occurrence],
    catalog: MeasureCatalog,
    entity: MeasureEntity,
    base: Dataset,
    dialect: SqlDialect,
    start: int = 0,
) -> list[str] | ComposeRefusal:
    """One EXISTS (or NOT EXISTS) per occurrence; aliases s<start>, s<start+1>, ... keep every subquery distinct."""
    if not occurrences:
        return []
    fact_column = _entity_column(catalog, base.name, entity, many_to_one=True)
    if isinstance(fact_column, ComposeRefusal):
        return fact_column
    terms: list[str] = []
    for i, occ in enumerate(occurrences, start):
        alias = f"s{i}"
        own = _entity_column(catalog, occ.segment.dataset, entity, many_to_one=False)
        if isinstance(own, ComposeRefusal):
            return own
        mixed = same_dialect(base, catalog.datasets[occ.segment.dataset])
        if mixed is not None:
            return mixed
        body = _segment_terms(occ.segment, occ.params, alias, catalog, dialect, occ.operators)
        if isinstance(body, ComposeRefusal):
            return body
        where = " AND ".join([f"{alias}.{own} = {FACT_ALIAS}.{fact_column}", *body])
        table = catalog.datasets[occ.segment.dataset].table
        exists = f"EXISTS (SELECT 1 FROM {table} {alias} WHERE {where})"
        terms.append(f"NOT {exists}" if occ.exclude else exists)
    return terms


def _is_row_filter(segment: SegmentDefinition, base: str) -> bool:
    """A mandatory filter on the base dataset filters its rows; elsewhere it selects members."""
    return segment.entity is None or segment.dataset == base


def _row_scope_terms(
    metric: MetricDefinitionRead, catalog: MeasureCatalog, base: Dataset, dialect: SqlDialect
) -> list[str] | ComposeRefusal:
    """Mandatory row-scope filters: WHERE terms on the base rows."""
    terms: list[str] = []
    for mandatory in metric.filters:
        seg = catalog.segments.get(mandatory.segment)
        if seg is None or not _is_row_filter(seg, base.name):
            continue
        if seg.dataset != base.name:
            return _refuse(RefusalReason.BAD_DEFINITION, f"row filter {seg.name!r} is not on {base.name!r}")
        body = _segment_terms(seg, dict(mandatory.values), FACT_ALIAS, catalog, dialect)
        if isinstance(body, ComposeRefusal):
            return body
        terms.extend(body)
    return terms


def _dimension_field(
    read: MetricRead, allowed: tuple[str, ...], catalog: MeasureCatalog
) -> DatasetField | ComposeRefusal:
    """The declared, allowed, non-time dimension a read groups by."""
    dataset, column = _split(read.group_by or "")
    declared = catalog.datasets[dataset].fields.get(column) if dataset in catalog.datasets else None
    if declared is None or not declared.dimension:
        return _refuse(RefusalReason.UNDECLARED_DIMENSION, f"{read.group_by!r} is not a declared dimension")
    if allowed and read.group_by not in allowed:
        return _refuse(RefusalReason.UNDECLARED_DIMENSION, f"{read.metric!r} does not allow {read.group_by!r}")
    if read.group_grain is not None and not declared.is_time:
        return _refuse(RefusalReason.GRAIN_MISMATCH, f"{read.group_by!r} is not a time field; it takes no grain")
    return declared


def _stored_zone(declared: DatasetField) -> ZoneInfo | ComposeRefusal:
    """The zone offset-less values were stored in."""
    tz = zone(declared.stored_timezone)
    if tz is None:
        return _refuse(RefusalReason.TIME_NOT_QUERYABLE, f"{declared.name!r} has no UTC offset and no stored timezone")
    return tz


def _local_time(column: str, declared: DatasetField, tz: str, dialect: SqlDialect) -> str | ComposeRefusal:
    """A time field as local time in ``tz``, for truncation to a grain key.

    An offset-less value is already local in its stored zone (its wall time is kept). It
    is converted to another zone only from UTC: elsewhere the engine would pick its own instant
    in a DST overlap.
    """
    if declared.datatype == "date":
        return column
    if declared.datatype != "dateTime":
        return dialect.in_zone(column, tz)
    stored = _stored_zone(declared)
    if isinstance(stored, ComposeRefusal):
        return stored
    if stored.key == tz:
        return column
    if stored.key == "UTC":
        return dialect.in_zone(dialect.stored(column, "UTC"), tz)
    return _refuse(
        RefusalReason.UNSUPPORTED_FEATURE, f"{declared.name!r} is stored in {stored.key}; keys in {tz} are not served"
    )


def _grain(read: MetricRead, metric: MetricDefinitionRead, declared: DatasetField) -> str | ComposeRefusal:
    """The grain to truncate to: the caller's, else the metric's default for its own time field."""
    own = read.group_by == metric.time_dimension
    if own and metric.time_semantics == "AS_OF":
        return _refuse(RefusalReason.GRAIN_MISMATCH, f"{metric.name!r} is as-of; it has no per-bucket as-of rule")
    grain = read.group_grain or (metric.default_time_grain if own else None) or declared.default_grain
    allowed = declared.grains or ((declared.default_grain,) if declared.default_grain else ())
    if grain not in allowed or grain not in GRAIN_FORMATS:
        return _refuse(RefusalReason.GRAIN_MISMATCH, f"{read.group_by!r} allows {list(declared.grains)}, not {grain}")
    return grain


def _time_key(
    read: MetricRead, metric: MetricDefinitionRead | None, declared: DatasetField, alias: str, dialect: SqlDialect
) -> tuple[str, str] | ComposeRefusal:
    """(key expression, grain) truncating a time field to its grain in the metric's timezone."""
    if metric is None or zone(metric.timezone) is None:
        return _refuse(RefusalReason.TIME_NOT_QUERYABLE, f"grouping by {read.group_by!r} needs a metric timezone")
    grain = _grain(read, metric, declared)
    if isinstance(grain, ComposeRefusal):
        return grain
    local = _local_time(f"{alias}.{declared.name}", declared, metric.timezone or "", dialect)
    if isinstance(local, ComposeRefusal):
        return local
    key = dialect.grain_key(local, grain)
    return key if isinstance(key, ComposeRefusal) else (key, grain)


def _dimension(
    read: MetricRead,
    metric: MetricDefinitionRead | None,
    catalog: MeasureCatalog,
    joins: _Joins,
    *,
    members: bool = False,
) -> tuple[str, str | None] | None | ComposeRefusal:
    """The rendered group key and its time grain, refusing anything but one declared, reachable dimension.

    Measures refuse a multi-valued dimension (a fact would sit in several groups);
    member counts admit it and report the overlap.
    """
    if read.group_by is None:
        return None
    declared = _dimension_field(read, metric.allowed_dimensions if metric else (), catalog)
    if isinstance(declared, ComposeRefusal):
        return declared
    if declared.multi_valued and not members:
        return _refuse(RefusalReason.FAN_OUT_REFUSED, f"{read.group_by!r} is multi-valued")
    dataset, column = _split(read.group_by)
    alias = joins.child_alias_for(dataset) if declared.multi_valued else joins.alias_for(dataset)
    if isinstance(alias, ComposeRefusal):
        return alias
    if not declared.is_time:
        return f"{alias}.{column}", None
    timed = _time_key(read, metric, declared, alias, joins.dialect)
    return timed if isinstance(timed, ComposeRefusal) else (joins.group_column(alias, timed[0]), timed[1])


def _typed_value(declared: DatasetField, value: object) -> object | ComposeRefusal:
    """A caller's filter value checked against its field: exact numbers for numeric fields, else strings."""
    if declared.datatype in NUMERIC_DATATYPES:
        ok = isinstance(value, (int, Decimal)) and not isinstance(value, bool)
        ok = ok and (not isinstance(value, Decimal) or value.is_finite())
    else:
        ok = isinstance(value, str)
    if not ok:
        return _refuse(
            RefusalReason.INVALID_TYPE, f"{value!r} does not fit {declared.datatype} field {declared.name!r}"
        )
    if declared.datatype in NUMERIC_DATATYPES and (too_many_digits(value) or too_many_fraction_digits(value)):
        return _refuse(RefusalReason.UNSUPPORTED_KIND, f"literals hold at most {MAX_DECIMAL_PRECISION} digits")
    return value


def _filter_literal(value: object, declared: DatasetField, dialect: SqlDialect) -> str | ComposeRefusal:
    """One filter value as a literal of the field's type where the engine needs one.

    Nothing is coerced, on any engine: a string is never a number or a boolean, and a boolean only
    fits a boolean field. A time value must parse as its field's type before any engine.
    """
    if isinstance(value, float):  # a JSON number written with a point: the decimal as written
        if not math.isfinite(value):
            return _refuse(RefusalReason.INVALID_TYPE, f"{value!r} is not a finite number")
        value = Decimal(repr(value))
    is_boolean, datatype = declared.datatype == "boolean", declared.datatype
    if isinstance(value, bool) != is_boolean or (datatype in NUMERIC_DATATYPES and isinstance(value, str)):
        return _refuse(RefusalReason.INVALID_TYPE, f"{value!r} does not fit {datatype} field {declared.name!r}")
    if dialect.typed_literals:
        return typed_literal(datatype, value, dialect)
    if is_boolean:
        return render_literal(value)
    if datatype in _TIME_DATATYPES:
        checked = typed_literal(datatype, value, dialect)  # PostgreSQL keeps the string's text once it parses
        if isinstance(checked, ComposeRefusal):
            return checked
    typed = _typed_value(declared, value)
    return typed if isinstance(typed, ComposeRefusal) else render_literal(typed)


def _filter_term(column: str, qf: QueryFilter, declared: DatasetField, dialect: SqlDialect) -> str | ComposeRefusal:
    """``column op value``, or for several values ``column [NOT] IN (...)``: any (equals) or none (notEquals)."""
    literals: list[str] = []
    for value in qf.values:
        literal = _filter_literal(value, declared, dialect)
        if isinstance(literal, ComposeRefusal):
            return literal
        literals.append(literal)
    if len(literals) == 1:
        return comparison(column, qf.op, literals[0])
    if qf.op not in _LIST_OPS:
        return _refuse(RefusalReason.INVALID_SHAPE, f"{qf.op} takes exactly one value")
    return f"{column} {_LIST_OPS[qf.op]} ({', '.join(literals)})"


_TIME_DATATYPES = frozenset({"date", "dateTime", "dateTimeStamp"})
_LIST_OPS = {Op.EQ: "IN", Op.NE: "NOT IN"}  # equals is any of the values, notEquals none of them


def _query_filter_terms(
    read: MetricRead, catalog: MeasureCatalog, joins: _Joins, allowed: tuple[str, ...]
) -> list[str] | ComposeRefusal:
    """Caller filters on fields the dataset declares filterable or the metric allows."""
    fields: list[DatasetField] = []
    for qf in read.filters:  # every field before any value's type
        dataset, column = _split(qf.field)
        declared = catalog.datasets[dataset].fields.get(column) if dataset in catalog.datasets else None
        if declared is None or not declared.filterable or (allowed and qf.field not in allowed):
            return _refuse(RefusalReason.UNDECLARED_FILTER, f"{qf.field!r} is not a declared filterable field")
        fields.append(declared)
    terms: list[str] = []
    for qf, declared in zip(read.filters, fields, strict=True):
        dataset, column = _split(qf.field)
        alias = joins.alias_for(dataset)
        if isinstance(alias, ComposeRefusal):
            return alias
        term = _filter_term(f"{alias}.{column}", qf, declared, joins.dialect)
        if isinstance(term, ComposeRefusal):
            return term
        terms.append(term)
    return terms


def _metric_and_base(
    read: MetricRead, catalog: MeasureCatalog
) -> tuple[MetricDefinitionRead, Dataset, SqlDialect] | ComposeRefusal:
    metric = catalog.metrics.get(read.metric)
    if metric is None:
        return _refuse(RefusalReason.UNKNOWN_METRIC, f"no metric {read.metric!r}")
    if metric.grain != "FACT":
        return _refuse(RefusalReason.UNSUPPORTED_FEATURE, f"{metric.name!r} has grain {metric.grain}")
    if read.entity not in catalog.entities:
        return _refuse(RefusalReason.INCOMPATIBLE_MEMBER, f"no entity {read.entity!r}")
    segments = _segments_refusal(read, catalog)
    if segments is not None:
        return segments
    base = catalog.datasets[metric.dataset]
    if not base.primary_key:
        return _refuse(
            RefusalReason.MISSING_DECLARATION,
            f"metric {metric.name!r}: its dataset {base.name!r} has no primary key, which the metric needs",
        )
    if len(base.primary_key) != 1:
        return _refuse(RefusalReason.MISSING_DECLARATION, f"{base.name!r} declares no single-column fact identity")
    dialect = dialect_of(base)
    return dialect if isinstance(dialect, ComposeRefusal) else (metric, base, dialect)


def _metric_time(
    metric: MetricDefinitionRead | None, catalog: MeasureCatalog, joins: _Joins
) -> tuple[str, DatasetField, ZoneInfo] | ComposeRefusal:
    """The metric's time column, its field and its declared timezone."""
    if metric is None or metric.time_dimension is None:
        return _refuse(RefusalReason.TIME_NOT_QUERYABLE, "the metric declares no time dimension")
    dataset, column = _split(metric.time_dimension)
    declared = catalog.datasets[dataset].fields.get(column)
    tz = zone(metric.timezone)
    if declared is None or not declared.is_time or tz is None:
        return _refuse(RefusalReason.BAD_DEFINITION, f"{metric.name!r} needs a declared time field and timezone")
    alias = joins.alias_for(dataset)
    if isinstance(alias, ComposeRefusal):
        return alias
    stored = _stored_zone(declared) if declared.datatype == "dateTime" else None
    return stored if isinstance(stored, ComposeRefusal) else (f"{alias}.{declared.name}", declared, tz)


def _bounds(declared: DatasetField, resolved: ResolvedRange, dialect: SqlDialect) -> tuple[str, str]:
    """[start, end) as dates, as stored-zone wall times for offset-less values, else as instants."""
    if declared.datatype == "date":
        start, end = resolved.start_date.isoformat(), resolved.end_date.isoformat()
        return f"CAST('{start}' AS DATE)", f"CAST('{end}' AS DATE)"
    stored = zone(declared.stored_timezone)
    if declared.datatype == "dateTime" and stored is not None:  # _metric_time refuses it without a zone
        start, end = (wall_bound(i, stored).isoformat(sep=" ") for i in (resolved.start, resolved.end))
        return f"CAST('{start}' AS TIMESTAMP)", f"CAST('{end}' AS TIMESTAMP)"
    return dialect.instant_literal(resolved.start), dialect.instant_literal(resolved.end)


def _time_terms(
    read: MetricRead, metric: MetricDefinitionRead | None, catalog: MeasureCatalog, joins: _Joins
) -> tuple[list[str], ResolvedRange | None] | ComposeRefusal:
    """[start, end) on the fact's time: dates for DATE fields, UTC instants otherwise."""
    if read.time_range is None:
        return [], None
    timed = _metric_time(metric, catalog, joins)
    if isinstance(timed, ComposeRefusal):
        return timed
    value, declared, tz = timed
    resolved = resolve(read.time_range, tz)
    if isinstance(resolved, ComposeRefusal):
        return resolved
    bounds = _bounds(declared, resolved, joins.dialect)
    if metric is not None and metric.time_semantics == "AS_OF":
        # The as-of point is the latest snapshot before the range end; the start does not bound it.
        return [f"{value} < {bounds[1]}"], resolved
    return [f"{value} >= {bounds[0]}", f"{value} < {bounds[1]}"], resolved


def _where(
    read: MetricRead, metric: MetricDefinitionRead | None, catalog: MeasureCatalog, base: Dataset, joins: _Joins
) -> tuple[list[str], ResolvedRange | None] | ComposeRefusal:
    rows = _row_scope_terms(metric, catalog, base, joins.dialect) if metric is not None else []
    if isinstance(rows, ComposeRefusal):
        return rows
    # A field its dataset declares filterable and, when the metric lists allowedFilters, listed.
    allowed = metric.allowed_filters if metric is not None else ()
    filters = _query_filter_terms(read, catalog, joins, allowed)
    if isinstance(filters, ComposeRefusal):
        return filters
    timed = _time_terms(read, metric, catalog, joins)
    if isinstance(timed, ComposeRefusal):
        return timed
    if read.segment_groups:
        grouped = _grouped_exists(read, catalog, metric.filters if metric is not None else (), base, joins.dialect)
        if isinstance(grouped, ComposeRefusal):
            return grouped
        return [*rows, *filters, *timed[0], *grouped], timed[1]
    occurrences = _occurrences(read, catalog, metric.filters if metric is not None else (), base.name)
    if isinstance(occurrences, ComposeRefusal):
        return occurrences
    any_of = read.segment_logic == "OR" and len(read.segments) > 1
    if any_of:  # the caller's segments first, as one group; mandatory filters after it
        occurrences = [o for o in occurrences if o.caller] + [o for o in occurrences if not o.caller]
    exists = _exists_terms(occurrences, catalog, catalog.entities[read.entity], base, joins.dialect)
    if isinstance(exists, ComposeRefusal):
        return exists
    if any_of:
        group = len(read.segments)
        exists = [f"({' OR '.join(exists[:group])})", *exists[group:]]
    return [*rows, *filters, *timed[0], *exists], timed[1]


def _grouped_exists(
    read: MetricRead,
    catalog: MeasureCatalog,
    mandatory_filters: tuple[MandatoryFilter, ...],
    base: Dataset,
    dialect: SqlDialect,
) -> list[str] | ComposeRefusal:
    """The call's items, its segments and each bracketed group, combined by its logic.

    A group is its own segments joined by its logic, in brackets. An excluded segment is a NOT EXISTS conjunct of
    an AND level (the validator's exclusion rule keeps it off an OR level). Mandatory filters stay AND-ed outside,
    as flat.
    """
    entity = catalog.entities[read.entity]
    top = _occurrences(read, catalog, mandatory_filters, base.name)
    if isinstance(top, ComposeRefusal):
        return top
    callers = [o for o in top if o.caller]
    items = _exists_terms(callers, catalog, entity, base, dialect)
    if isinstance(items, ComposeRefusal):
        return items
    used = len(callers)
    for group in read.segment_groups:
        occurrences = _occurrences(replace(read, segments=group.segments), catalog, (), base.name)
        if isinstance(occurrences, ComposeRefusal):
            return occurrences
        terms = _exists_terms(occurrences, catalog, entity, base, dialect, used)
        if isinstance(terms, ComposeRefusal):
            return terms
        used += len(occurrences)
        items.append(f"({f' {group.logic} '.join(terms)})")
    fixed = _exists_terms([o for o in top if not o.caller], catalog, entity, base, dialect, used)
    if isinstance(fixed, ComposeRefusal):
        return fixed
    level = items if read.segment_logic == "AND" else [f"({' OR '.join(items)})"]
    return [*level, *fixed]


def _level_refusal(logic: str, segments: tuple[BoundSegment, ...], groups: int) -> ComposeRefusal | None:
    """Exclusion beside a positive item of an AND level; a group is one positive item of its level."""
    excluded = sum(1 for s in segments if s.exclude)
    if not excluded:
        return None
    if logic == "OR" and len(segments) + groups > 1:
        return _refuse(RefusalReason.UNSUPPORTED_FEATURE, "an excluded segment needs an AND group")
    if excluded == len(segments) + groups:
        return _refuse(RefusalReason.UNSUPPORTED_FEATURE, "exclusion needs at least one positive segment")
    return None


def _segments_refusal(read: MetricRead, catalog: MeasureCatalog) -> ComposeRefusal | None:
    """The logic's enum, the segment ceiling, and exclusion beside a positive AND segment.

    A grouped read counts every segment against the ceiling and holds the exclusion rule at each level.
    """
    everything = [*read.segments, *(s for g in read.segment_groups for s in g.segments)]
    excluded = sum(1 for s in everything if s.exclude)
    limits = segment_logic_refusal(read.segment_logic) or segment_limits_refusal(
        len(everything), excluded, max_conditions=catalog.max_segments, allow_exclusion=catalog.allow_exclusion
    )
    if limits is not None:
        return limits
    if read.segment_groups:
        levels = [(read.segment_logic, read.segments, len(read.segment_groups))]
        levels += [(g.logic, g.segments, 0) for g in read.segment_groups]
        return next((r for logic, s, n in levels if (r := _level_refusal(logic, s, n)) is not None), None)
    if not excluded:
        return None
    if read.segment_logic == "OR" and len(read.segments) > 1:
        return _refuse(RefusalReason.UNSUPPORTED_FEATURE, "an excluded segment needs an AND group")
    if excluded == len(read.segments):
        return _refuse(RefusalReason.UNSUPPORTED_FEATURE, "exclusion needs at least one positive segment")
    return None


def _assemble(cells: str, joins: _Joins, wheres: list[str], group_key: str | None, limit: int) -> str:
    projection = cells if group_key is None else f"GROUPING({group_key}) AS is_total, {group_key} AS group_key, {cells}"
    clauses = [
        f"SELECT {projection}",
        *joins.sources(),
        f"WHERE {' AND '.join(wheres)}" if wheres else "",
    ]
    if group_key is not None:
        clauses += [
            f"GROUP BY GROUPING SETS (({group_key}), ())",
            "ORDER BY is_total DESC, group_key NULLS LAST",
            f"LIMIT {limit}",
        ]
    return "\n".join(c for c in clauses if c)


def _compile_member_count(
    read: MetricRead, catalog: MeasureCatalog, *, members: bool = False
) -> CompiledRead | ComposeRefusal:
    """COUNT(DISTINCT entity key) FROM the entity dataset; grouped, with the total for coverage.

    ``members`` selects the counted keys instead: DISTINCT under the same FROM and WHERE, never grouped.
    """
    entity = catalog.entities.get(read.entity)
    if entity is None:
        return _refuse(RefusalReason.INCOMPATIBLE_MEMBER, f"no entity {read.entity!r}")
    segments = _segments_refusal(read, catalog)
    if segments is not None:
        return segments
    base = catalog.datasets[entity.dataset]
    dialect = dialect_of(base)
    if isinstance(dialect, ComposeRefusal):
        return dialect
    joins = _Joins(catalog, base, dialect)
    grouped = _dimension(read, None, catalog, joins, members=True)
    if isinstance(grouped, ComposeRefusal):
        return grouped
    group_key = grouped[0] if grouped else None
    if members and group_key is not None:
        return _refuse(RefusalReason.UNSUPPORTED_FEATURE, "a members read is not grouped")
    where = _where(read, None, catalog, base, joins)
    if isinstance(where, ComposeRefusal):
        return where
    counted = f"{FACT_ALIAS}.{entity.key}"
    cells = f"DISTINCT {counted} AS member" if members else f"COUNT(DISTINCT {counted}) AS member_count"
    sql = _assemble(cells, joins, where[0], group_key, catalog.max_groups + 2)
    declared = _dimension_field(read, (), catalog) if group_key is not None else None
    overlap = isinstance(declared, DatasetField) and declared.multi_valued
    return CompiledRead(sql, None, group_key is not None, catalog.max_groups, overlap=overlap, dialect=dialect.name)


def compile_members(read: MetricRead, catalog: MeasureCatalog) -> CompiledRead | ComposeRefusal:
    """The members a member-count ``read`` counts, one row per member key."""
    if not read.segments and not read.segment_groups and not read.filters:  # never bound; refused here too
        return _refuse(
            RefusalReason.UNSUPPORTED_COMPOSITION, "a members read names its member set: a segment or a filter"
        )
    return compile_read(read, catalog, members=True)


def compile_read(read: MetricRead, catalog: MeasureCatalog, *, members: bool = False) -> CompiledRead | ComposeRefusal:
    """Compile ``read`` against ``catalog`` to one statement, or refuse with a typed reason."""
    if members and read.metric != MEMBER_COUNT:
        return _refuse(RefusalReason.UNSUPPORTED_FEATURE, f"members are the member set of a {MEMBER_COUNT} read")
    try:
        compiled = _compile_member_count(read, catalog, members=True) if members else _compile(read, catalog)
    except KeyError as missing:
        # Every lookup by dataset name goes through catalog.datasets; a projection may leave a
        # dataset out (a graph class, a column alias), and the read then cannot be compiled.
        return _refuse(RefusalReason.BAD_DEFINITION, f"dataset {missing} is not in the catalog")
    if isinstance(compiled, ComposeRefusal):
        return compiled
    reserved = reserved_identifier(compiled.sql, DIALECTS[compiled.dialect])
    if reserved is not None:
        return _refuse(RefusalReason.UNSUPPORTED_KIND, f"{compiled.dialect} reserves {reserved!r} as an identifier")
    return compiled


def _compile(read: MetricRead, catalog: MeasureCatalog) -> CompiledRead | ComposeRefusal:
    if read.metric == MEMBER_COUNT:
        return _compile_member_count(read, catalog)
    resolved = _metric_and_base(read, catalog)
    if isinstance(resolved, ComposeRefusal):
        return resolved
    metric, base, dialect = resolved
    declared = _measure_field(metric, base)
    if isinstance(declared, ComposeRefusal):
        return declared
    joins = _Joins(catalog, base, dialect)
    grouped = _dimension(read, metric, catalog, joins)
    if isinstance(grouped, ComposeRefusal):
        return grouped
    where = _where(read, metric, catalog, base, joins)
    if isinstance(where, ComposeRefusal):
        return where
    value = "" if declared is None else f"{FACT_ALIAS}.{declared.name}"
    cells = aggregate_cells(aggregate_row(metric.agg), value, f"{FACT_ALIAS}.{base.primary_key[0]}")
    if metric.time_semantics == "AS_OF":
        return _compile_as_of(read, metric, catalog, base, joins, cells, where, _avg_scale(metric, declared))
    group_key, grain = grouped if grouped else (None, None)
    sql = _assemble(cells, joins, where[0], group_key, catalog.max_groups + 2)
    reported = where[1].reported if where[1] else None
    scale = _avg_scale(metric, declared)
    return CompiledRead(
        sql, metric.agg, group_key is not None, catalog.max_groups, scale, False, grain, reported, dialect=base.dialect
    )


def _compile_as_of(
    read: MetricRead,
    metric: MetricDefinitionRead,
    catalog: MeasureCatalog,
    base: Dataset,
    joins: _Joins,
    cells: str,
    where: tuple[list[str], ResolvedRange | None],
    scale: int | None,
) -> CompiledRead | ComposeRefusal:
    """An AS_OF metric at its single as-of point: the latest snapshot date in range.

    One statement: the snapshot rows grouped by their date, newest first, LIMIT 1, so a range
    never sums snapshots across dates.
    """
    if read.group_by is not None:
        return _refuse(
            RefusalReason.UNSUPPORTED_FEATURE, f"{metric.name!r} is as-of; grouped as-of reads are not served"
        )
    timed = _metric_time(metric, catalog, joins)
    if isinstance(timed, ComposeRefusal):
        return timed
    value, declared, _ = timed
    # A snapshot is a local date in the metric's timezone, never a raw instant.
    local = _local_time(value, declared, metric.timezone or "", joins.dialect)
    as_of = (
        local
        if isinstance(local, ComposeRefusal) or declared.datatype == "date"
        else joins.dialect.grain_key(local, "DAY")
    )
    if isinstance(as_of, ComposeRefusal):
        return as_of
    clauses = [
        f"SELECT {as_of} AS as_of, {cells}",
        *joins.sources(),
        f"WHERE {' AND '.join(where[0])}" if where[0] else "",
        f"GROUP BY {as_of}",
        "ORDER BY as_of DESC NULLS LAST",
        "LIMIT 1",
    ]
    reported = where[1].reported if where[1] else None
    sql = "\n".join(c for c in clauses if c)
    return CompiledRead(
        sql, metric.agg, False, catalog.max_groups, scale, False, None, reported, as_of=True, dialect=base.dialect
    )
