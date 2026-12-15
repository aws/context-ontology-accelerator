# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Dual reader and explicit migration for stored ``fragmentSpec`` records (LTR §4).

Reading: ``split_fragment`` splits one stored FragmentSpec in memory into the entity
(member key, dimensions, dimension joins, matching hints), the segment (joins, filters,
parameters, presets) and one metric per measure. The split is lossless: ``join_split``
rebuilds the identical FragmentSpec, so serving through the split cannot change an
answer. Reading never rewrites a stored record.

Migration: ``migrate_fragments`` writes target objects for a record only when nothing has
to be guessed, and reports every record as ``migrated``, ``needs_author`` or ``refused``.
A join becomes a relationship only when its cardinality is declared ``many_to_one`` or
``one_to_one``; ``one_to_many`` is also the storage default, so it is never inferred.
Records that share a table, member key and source but map a dimension name to
different columns are refused together, in any order. A fragment's
``count`` measure becomes ``member_count``, COUNT_DISTINCT of the entity key.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from coa_common.fragment_contract import Filter, FragmentSpec, Join, MetricMeasure, MetricParameter
from coa_common.governed_model._shape import is_iri
from coa_common.governed_model.datasets import Dataset
from coa_common.governed_model.metrics import AggMeasure, decode_metric, encode_metric
from coa_common.governed_model.refusals import CONFLICTING_ENTITY, CORRUPT_RECORD, ModelError
from coa_common.governed_model.segments import decode_segment, encode_segment

DECLARED_CARDINALITIES = {"many_to_one": "MANY_TO_ONE", "one_to_one": "ONE_TO_ONE"}
_TARGET_AGG = {"count": "COUNT_DISTINCT", "sum": "SUM", "avg": "AVG", "min": "MIN", "max": "MAX"}


@dataclass(frozen=True)
class FragmentRecord:
    """One stored fragment metric record."""

    name: str
    data_source_id: str
    source_table: str
    spec: FragmentSpec


@dataclass(frozen=True)
class ReadResult:
    """One listed record: readable, or flagged corrupt with a code."""

    name: str
    record: FragmentRecord | None
    code: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class SplitEntity:
    """The member-space half of a fragment."""

    dataset: str
    member_key: str
    dimensions: tuple[tuple[str, str], ...]
    dimension_joins: tuple[tuple[str, Join], ...]
    subject: tuple[str, ...]
    numeric: tuple[str, ...]


@dataclass(frozen=True)
class SplitSegment:
    """The member-predicate half of a fragment."""

    name: str
    joins: tuple[Join, ...]
    filters: tuple[Filter, ...]
    parameters: tuple[MetricParameter, ...]
    presets: dict[str, dict[str, Any]]


@dataclass(frozen=True)
class SplitMetric:
    """One measure, with its target measure form."""

    measure: MetricMeasure
    member_count: bool
    target: AggMeasure | None


@dataclass(frozen=True)
class FragmentSplit:
    """A fragment record split into entity, segment and metrics."""

    name: str
    data_source_id: str
    entity: SplitEntity
    segment: SplitSegment
    metrics: tuple[SplitMetric, ...]


@dataclass(frozen=True)
class MigrationRow:
    """The per-record migration report."""

    name: str
    status: str
    code: str | None = None
    reason: str = ""


# -- reading -----------------------------------------------------------------------------


def read_fragment_records(raw: list[dict[str, Any]]) -> list[ReadResult]:
    """Parse stored records; a corrupt literal is listed with ``corrupt_record``, never dropped."""
    out = []
    for row in raw:
        try:
            spec = FragmentSpec.from_json(row["fragmentSpec"])
            out.append(
                ReadResult(row["name"], FragmentRecord(row["name"], row["dataSourceId"], row["sourceTable"], spec))
            )
        except (ValueError, TypeError, KeyError) as exc:
            out.append(ReadResult(str(row.get("name", "")), None, CORRUPT_RECORD, f"{type(exc).__name__}: {exc}"))
    return out


def _aliases(record: FragmentRecord) -> dict[str, str]:
    """Alias -> table for the base table and every join the fragment declares."""
    spec = record.spec
    joins = [*spec.joins, *spec.dimension_joins.values(), *(j for m in spec.measures for j in m.joins)]
    aliases = {spec.member_key.partition(".")[0]: record.source_table}
    aliases.update({j.alias: j.table for j in joins})
    return aliases


def _target(measure: MetricMeasure, aliases: dict[str, str], key: str) -> tuple[bool, AggMeasure | None]:
    alias, _, column = (key if measure.agg == "count" else measure.column).partition(".")
    table = aliases.get(alias)
    agg = _TARGET_AGG.get(measure.agg)
    if table is None or agg is None:
        return measure.agg == "count", None
    return measure.agg == "count", AggMeasure(agg, f"{table}.{column}")


def split_fragment(record: FragmentRecord) -> FragmentSplit:
    """Split one fragment in memory; nothing is stored or rewritten."""
    spec = record.spec
    aliases = _aliases(record)
    entity = SplitEntity(
        dataset=record.source_table,
        member_key=spec.member_key,
        dimensions=tuple(spec.dimensions.items()),
        dimension_joins=tuple(spec.dimension_joins.items()),
        subject=tuple(spec.subject),
        numeric=tuple(spec.numeric),
    )
    segment = SplitSegment(record.name, tuple(spec.joins), tuple(spec.filters), tuple(spec.parameters), spec.presets)
    metrics = tuple(SplitMetric(m, *_target(m, aliases, spec.member_key)) for m in spec.measures)
    return FragmentSplit(record.name, record.data_source_id, entity, segment, metrics)


def join_split(split: FragmentSplit) -> FragmentSpec:
    """Rebuild the FragmentSpec the split came from."""
    return FragmentSpec(
        member_key=split.entity.member_key,
        joins=list(split.segment.joins),
        filters=list(split.segment.filters),
        parameters=list(split.segment.parameters),
        presets=split.segment.presets,
        dimensions=dict(split.entity.dimensions),
        dimension_joins=dict(split.entity.dimension_joins),
        subject=list(split.entity.subject),
        numeric=list(split.entity.numeric),
        measures=[m.measure for m in split.metrics],
    )


# -- conflicts ---------------------------------------------------------------------------


def member_space_conflicts(records: list[FragmentRecord], dataset_for: dict[str, str] | None = None) -> dict[str, str]:
    """Records on one (source, table) whose member spaces disagree, order-independent.

    They disagree when their member keys differ (one entity per dataset) or when one
    dimension name maps to different columns (by default). Records the author maps to
    different datasets (``dataset_for``) are different member spaces even on one table.
    """
    mapped = dataset_for or {}
    groups: dict[tuple[str, str, str], list[FragmentRecord]] = defaultdict(list)
    for record in records:
        groups[(record.data_source_id, record.source_table, mapped.get(record.name, ""))].append(record)
    conflicts: dict[str, str] = {}
    for (source, table, _), members in groups.items():
        keys = {record.spec.member_key for record in members}
        hints = {(tuple(sorted(r.spec.subject)), tuple(sorted(r.spec.numeric))) for r in members}
        columns: dict[str, set[str]] = defaultdict(set)
        for record in members:
            for name, column in record.spec.dimensions.items():
                columns[name].add(column)
        clashing = sorted(name for name, seen in columns.items() if len(seen) > 1)
        if len(keys) > 1 or clashing or len(hints) > 1:
            reason = (
                f"{table} ({source}): member keys {sorted(keys)}, dimensions mapped differently {clashing}, "
                f"matching hints {sorted(hints)}"
            )
            conflicts.update({record.name: reason for record in members})
    return conflicts


# -- migration ---------------------------------------------------------------------------


class _NeedsAuthor(Exception):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code, self.reason = code, reason


@dataclass(frozen=True)
class _Resolver:
    """Alias -> declared dataset, found by source binding (never by assuming name == table)."""

    datasets: dict[str, Dataset]

    @classmethod
    def build(cls, catalog: Any, namespace: str, record: FragmentRecord, mapped: str | None) -> _Resolver:
        bound: dict[str, list[Dataset]] = defaultdict(list)
        for d in catalog.datasets(namespace):
            if d.source.data_source_id == record.data_source_id and d.source.table is not None:
                bound[d.source.table].append(d)
        base_alias = record.spec.member_key.partition(".")[0]
        return cls(
            {
                alias: _pick(bound[table], table, mapped if alias == base_alias else None)
                for alias, table in _aliases(record).items()
            }
        )

    def field(self, ref: str) -> tuple[Dataset, str]:
        """``alias.column`` -> (dataset, name of the field whose column it is)."""
        alias, _, column = ref.partition(".")
        dataset = self.datasets.get(alias)
        found = None if dataset is None else next((f for f in dataset.fields if f.column == column), None)
        if dataset is None or found is None:
            raise _NeedsAuthor("undeclared_column", f"{ref} is not a declared field")
        return dataset, found.name


def _pick(candidates: list[Dataset], table: str, mapped: str | None) -> Dataset:
    """The one dataset bound to ``table``: the author's mapping, or the only binding."""
    if mapped is not None:
        chosen = [d for d in candidates if d.name == mapped]
        if not chosen:
            raise _NeedsAuthor("unbound_mapping", f"dataset {mapped} does not bind table {table}")
        return chosen[0]
    if not candidates:
        raise _NeedsAuthor("undeclared_dataset", f"no dataset binds table {table}")
    if len(candidates) > 1:
        raise _NeedsAuthor("ambiguous_dataset", f"{sorted(d.name for d in candidates)} all bind {table}; map one")
    return candidates[0]


def _scope_alias(record: FragmentRecord) -> str:
    owners = sorted({f.column.partition(".")[0] for f in record.spec.filters})
    if len(owners) > 1:
        raise _NeedsAuthor("multi_dataset_predicate", f"filters read more than one dataset: {owners}")
    return owners[0] if owners else record.spec.member_key.partition(".")[0]


def _parameter_doc(p: MetricParameter, class_iris: dict[str, str]) -> dict[str, Any]:
    if p.type not in ("number", "enum", "entity"):
        raise _NeedsAuthor("unsupported_parameter", f"parameter {p.name} has type {p.type}; time is a dimension now")
    entity_class = class_iris.get(p.entity_class, p.entity_class)
    if p.type == "entity" and not is_iri(entity_class):
        raise _NeedsAuthor("entity_class_not_iri", f"parameter {p.name} entity class {p.entity_class!r} is not an IRI")
    doc: dict[str, Any] = {"name": p.name, "type": p.type}
    optional = {"minimum": p.minimum, "maximum": p.maximum, "default": p.default}
    doc.update({k: str(v) for k, v in optional.items() if v is not None})
    if p.allowed_values:
        doc["allowedValues"] = list(p.allowed_values)
    if p.type == "entity":
        doc["entityClass"] = entity_class
    return doc


def _value(f: Filter) -> dict[str, Any]:
    if f.param is not None:
        return {"param": f.param}
    if isinstance(f.value, bool):
        return {"boolean": f.value}
    if isinstance(f.value, (int, float, Decimal)):
        return {"number": str(f.value)}
    return {"string": f.value}


def _declared(rels: list[Any], ends: tuple[str, str], columns: tuple[list[str], list[str]]) -> bool:
    """Whether the namespace already declares this join, in either direction, on the same columns."""
    for rel in rels:
        if (rel.from_dataset, rel.to_dataset) == ends and (list(rel.from_columns), list(rel.to_columns)) == columns:
            return True
        reverse = (list(rel.to_columns), list(rel.from_columns))
        if (rel.to_dataset, rel.from_dataset) == ends and reverse == columns:
            return True
    return False


def _relationship_doc(join: Join, base_alias: str, resolve: _Resolver, rels: list[Any]) -> dict[str, Any] | None:
    """The relationship to create for a join; None when the author already declared it."""
    sides = [(on.left, on.right) if on.right.startswith(f"{base_alias}.") else (on.right, on.left) for on in join.on]
    base, other = resolve.datasets[base_alias], resolve.datasets[join.alias]
    columns = ([resolve.field(b)[1] for _, b in sides], [resolve.field(o)[1] for o, _ in sides])
    if _declared(rels, (base.name, other.name), columns):
        return None
    cardinality = DECLARED_CARDINALITIES.get(join.relationship)
    if cardinality is None:
        raise _NeedsAuthor("undeclared_cardinality", f"join to {join.table} is {join.relationship}; not inferred")
    return {
        "name": f"{base.name}_to_{other.name}",
        "from": base.name,
        "to": other.name,
        "cardinality": cardinality,
        "fromColumns": [resolve.field(b)[1] for _, b in sides],
        "toColumns": [resolve.field(o)[1] for o, _ in sides],
    }


def _entity_doc(record: FragmentRecord, resolve: _Resolver, group_dims: dict[str, str]) -> dict[str, Any]:
    """The entity for the record's member-space group: the union of the group's dimensions, so names never matter."""
    base, key = resolve.field(record.spec.member_key)
    dimensions = []
    for name, column in sorted(group_dims.items()):
        dataset, field_name = resolve.field(column)
        if field_name != name:
            raise _NeedsAuthor("dimension_name_mismatch", f"dimension {name} maps to field {field_name} of {column}")
        dimensions.append(f"{dataset.name}.{field_name}")
    return {
        "name": f"{base.name}_member",
        "identity": {"kind": "SQL_KEY", "dataset": base.name, "key": [key]},
        "dimensions": dimensions,
        "matching": {"subject": list(record.spec.subject), "numeric": list(record.spec.numeric)},
    }


def _segment_doc(record: FragmentRecord, resolve: _Resolver, class_iris: dict[str, str]) -> dict[str, Any]:
    scope = resolve.datasets[_scope_alias(record)]
    spec = record.spec
    return {
        "name": record.name,
        "scope": {"dataset": scope.name},
        "parameters": [_parameter_doc(p, class_iris) for p in spec.parameters],
        "presets": {k: {n: str(v) for n, v in b.items()} for k, b in spec.presets.items()},
        "body": {
            "sql": {
                "predicate": {
                    "all": [
                        {"field": resolve.field(f.column)[1], "op": f.op.upper(), "value": _value(f)}
                        for f in spec.filters
                    ]
                }
            }
        },
    }


def _metric_doc(record: FragmentRecord, m: MetricMeasure, resolve: _Resolver) -> dict[str, Any]:
    agg = _TARGET_AGG.get(m.agg)
    if agg is None:
        raise _NeedsAuthor("unsupported_measure", f"measure {m.name} has no target aggregate for {m.agg}")
    dataset, field_name = resolve.field(record.spec.member_key if m.agg == "count" else m.column)
    return {
        "name": f"{record.name}_{m.name}",
        "dataset": dataset.name,
        "measure": {"agg": agg, "field": f"{dataset.name}.{field_name}"},
    }


def _plan(
    catalog: Any, namespace: str, record: FragmentRecord, inputs: dict[str, Any], mapped: str | None
) -> dict[str, Any]:
    """The target documents for one record, or ``_NeedsAuthor``."""
    spec = record.spec
    if not spec.filters:
        raise _NeedsAuthor("empty_predicate", "a filterless fragment selects every member; a segment needs a predicate")
    if spec.dimension_joins or any(m.joins or m.filters or m.parameters for m in spec.measures):
        raise _NeedsAuthor("unsupported_shape", "dimension joins or measure-scoped joins/filters need an author")
    resolve = _Resolver.build(catalog, namespace, record, mapped)
    base_alias = spec.member_key.partition(".")[0]
    rels = catalog.relationships(namespace)
    planned = [_relationship_doc(j, base_alias, resolve, rels) for j in spec.joins]
    return {
        "entity": _entity_doc(record, resolve, inputs["group_dims"].get(record.name, dict(spec.dimensions))),
        "relationships": [r for r in planned if r is not None],
        "segment": _segment_doc(record, resolve, inputs["class_iris"]),
        "metrics": [_metric_doc(record, m, resolve) for m in spec.measures],
    }


def _stored_entity(catalog: Any, namespace: str, planned: dict[str, Any]) -> Any:
    """The stored entity on the planned dataset, or None; refuses one whose member space differs."""
    dataset = planned["identity"]["dataset"]
    for entity in catalog.entities(namespace):
        if getattr(entity.identity, "dataset", None) != dataset:
            continue
        if list(entity.identity.key) != planned["identity"]["key"]:
            raise ModelError(
                CONFLICTING_ENTITY, f"entity {entity.name!r} keys {dataset} by {list(entity.identity.key)}"
            )
        missing = sorted(set(planned["dimensions"]) - set(entity.dimensions))
        if missing:
            raise ModelError(CONFLICTING_ENTITY, f"entity {entity.name!r} on {dataset} does not declare {missing}")
        return entity
    return None


def _stored_dimension_clash(catalog: Any, namespace: str, dimensions: tuple[str, ...], record: FragmentRecord) -> None:
    """Each stored dimension is compared with the column of the dataset it names, which may be a joined one."""
    for ref in dimensions:
        name = ref.partition(".")[2]
        column = record.spec.dimensions.get(name)
        stored = catalog.resolve_field(namespace, ref)[1].column
        if column is not None and column.partition(".")[2] != stored:
            raise ModelError(CONFLICTING_ENTITY, f"dimension {name} is {stored} on {ref}, not {column}")


def _stored_clash(catalog: Any, namespace: str, record: FragmentRecord, mapped: str | None) -> None:
    """Refuse a record whose key or dimension columns disagree with its dataset's stored entity, across imports."""
    bound = [
        d
        for d in catalog.datasets(namespace)
        if d.source.data_source_id == record.data_source_id and d.source.table == record.source_table
    ]
    if mapped is None and len(bound) > 1:
        return  # ambiguous binding: planning reports needs_author ambiguous_dataset
    for dataset in [d for d in bound if mapped is None or d.name == mapped]:
        for entity in catalog.entities(namespace):
            if getattr(entity.identity, "dataset", None) != dataset.name:
                continue
            columns = {f.name: f.column for f in dataset.fields}
            stored_key = [columns.get(k) for k in entity.identity.key]
            if stored_key != [record.spec.member_key.partition(".")[2]]:
                raise ModelError(CONFLICTING_ENTITY, f"entity {entity.name!r} keys {dataset.name} by {stored_key}")
            if (sorted(entity.subject), sorted(entity.numeric)) != (
                sorted(record.spec.subject),
                sorted(record.spec.numeric),
            ):
                raise ModelError(
                    CONFLICTING_ENTITY, f"entity {entity.name!r} has other matching hints than {record.name}"
                )
            _stored_dimension_clash(catalog, namespace, entity.dimensions, record)


def _existing_segment(catalog: Any, namespace: str, planned: dict[str, Any]) -> Any:
    return next(
        (
            s
            for s in catalog.segments(namespace)
            if s.name == planned["name"] and s.scope.dataset == planned["scope"]["dataset"]
        ),
        None,
    )


def _unchanged(catalog: Any, namespace: str, plan: dict[str, Any], segment: Any) -> bool:
    """A re-run: the stored segment and metrics equal the plan (relationships are reused by name)."""
    if encode_segment(segment) != encode_segment(decode_segment(plan["segment"], segment.segment_id)):
        return False
    stored = {encode_metric(m)["name"]: encode_metric(m) for m in catalog.metrics(namespace)}
    for doc in plan["metrics"]:
        expected = encode_metric(decode_metric({**doc, "filters": [{"segment": segment.segment_id}]}, "-"))
        if stored.get(doc["name"]) != expected:
            return False
    return True


def _write(catalog: Any, namespace: str, plan: dict[str, Any], principal: str) -> None:
    if _stored_entity(catalog, namespace, plan["entity"]) is None:
        catalog.create_entity(namespace, plan["entity"])
    known = set(catalog.relationship_names(namespace))
    for rel in plan["relationships"]:
        if rel["name"] not in known:
            catalog.create_relationship(namespace, rel)
    segment = catalog.create_segment(namespace, plan["segment"])
    for doc in plan["metrics"]:
        catalog.create_metric(namespace, {**doc, "filters": [{"segment": segment.segment_id}]}, principal)


def _migrate_one(
    catalog: Any, namespace: str, record: FragmentRecord, principal: str, inputs: dict[str, Any]
) -> MigrationRow:
    mapped = inputs["dataset_for"].get(record.name)
    try:
        _stored_clash(catalog, namespace, record, mapped)
        plan = _plan(catalog, namespace, record, inputs, mapped)
        _stored_entity(catalog, namespace, plan["entity"])
        segment = _existing_segment(catalog, namespace, plan["segment"])
        if segment is not None and _unchanged(catalog, namespace, plan, segment):
            return MigrationRow(record.name, "unchanged")
        catalog.atomically(lambda: _write(catalog, namespace, plan, principal))
    except _NeedsAuthor as need:
        return MigrationRow(record.name, "needs_author", need.code, need.reason)
    except ModelError as error:
        return MigrationRow(record.name, "refused", error.code, error.message)
    return MigrationRow(record.name, "migrated")


def _group_dims(records: list[FragmentRecord], mapped: dict[str, str]) -> dict[str, dict[str, str]]:
    """Per record: the union of the dimensions of every record in its member-space group."""
    groups: dict[tuple[str, str, str, str], dict[str, str]] = defaultdict(dict)
    keys = {}
    for record in records:
        key = (record.data_source_id, record.source_table, mapped.get(record.name, ""), record.spec.member_key)
        groups[key].update(record.spec.dimensions)
        keys[record.name] = key
    return {name: dict(groups[key]) for name, key in keys.items()}


def migrate_fragments(
    catalog: Any,
    namespace: str,
    records: list[FragmentRecord],
    principal: str,
    class_iris: dict[str, str] | None = None,
    dataset_for: dict[str, str] | None = None,
) -> list[MigrationRow]:
    """Explicitly migrate fragment records; report every one, and never rewrite the input.

    Two author inputs, both explicit: ``class_iris`` maps a fragment's entity class name to the IRI the
    target model needs, and ``dataset_for`` maps a record to the dataset holding its member space
    when several datasets bind its table.
    """
    mapped = dataset_for or {}
    inputs: dict[str, Any] = {
        "class_iris": class_iris or {},
        "dataset_for": mapped,
        "group_dims": _group_dims(records, mapped),
    }
    conflicts = member_space_conflicts(records, mapped)
    rows = []
    for record in sorted(records, key=lambda r: r.name):
        if record.name in conflicts:
            rows.append(MigrationRow(record.name, "refused", CONFLICTING_ENTITY, conflicts[record.name]))
        else:
            rows.append(_migrate_one(catalog, namespace, record, principal, inputs))
    return rows


def as_json(rows: list[MigrationRow]) -> str:
    """The migration report as JSON."""
    return json.dumps([row.__dict__ for row in rows], indent=1)
