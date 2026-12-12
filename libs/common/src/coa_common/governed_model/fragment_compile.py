# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compile governed objects to the fragment route's input.

Until the native compiler reads governed objects directly, a stored segment, its entity,
the relationship between them and the metrics that filter on the segment compile to the
FragmentSpec the existing fragment route serves. Only the stored objects are read; no
fragment record is consulted. Aliases are deterministic: ``m`` for the entity's dataset,
``t1`` for a scope dataset joined to it.
"""

from __future__ import annotations

from typing import Any

from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model.bodies import Literal, Param, SqlBody
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import Dataset
from coa_common.governed_model.entities import Entity, SqlKeyIdentity
from coa_common.governed_model.metrics import AggMeasure
from coa_common.governed_model.refusals import SCHEMA_VALIDATION, UNSUPPORTED_CAPABILITY, ModelError
from coa_common.governed_model.relationships import Relationship
from coa_common.governed_model.segments import Segment

BASE, SCOPE = "m", "t1"
_FRAGMENT_AGG = {"COUNT_DISTINCT": "count", "SUM": "sum", "AVG": "avg", "MIN": "min", "MAX": "max"}


def _column(dataset: Dataset, field_name: str) -> str:
    found = dataset.field(field_name)
    if found is None or found.column is None:
        raise ModelError(SCHEMA_VALIDATION, f"{dataset.name}.{field_name} has no column")
    return found.column


def _entity_for(catalog: Catalog, namespace: str, segment: Segment) -> Entity:
    if segment.scope.entity_id is not None:
        return catalog.get_entity(namespace, segment.scope.entity_id)
    scope = segment.scope.dataset or ""
    linked = {scope} | {r.to_dataset for r in catalog.relationships(namespace) if r.from_dataset == scope}
    linked |= {r.from_dataset for r in catalog.relationships(namespace) if r.to_dataset == scope}
    candidates = [
        e
        for e in catalog.entities(namespace)
        if isinstance(e.identity, SqlKeyIdentity) and e.identity.dataset in linked
    ]
    own = [e for e in candidates if getattr(e.identity, "dataset", None) == scope]
    chosen = own or candidates
    if len(chosen) != 1:
        raise ModelError(SCHEMA_VALIDATION, f"segment {segment.name!r} has no single member entity")
    return chosen[0]


def _join(rel: Relationship, base: Dataset, scope: Dataset) -> dict[str, Any]:
    """The fragment join from the member side to the scope dataset, with the cardinality seen from the members."""
    if (rel.from_dataset, rel.to_dataset) == (scope.name, base.name):
        pairs, cardinality = zip(rel.from_columns, rel.to_columns, strict=True), "one_to_many"
    else:
        pairs, cardinality = zip(rel.to_columns, rel.from_columns, strict=True), "many_to_one"
    if rel.cardinality == "ONE_TO_ONE":
        cardinality = "one_to_one"
    if rel.demoted:
        cardinality = "one_to_many"  # a demoted declaration is undeclared, so fan-out rules apply
    on = [{"left": f"{SCOPE}.{_column(scope, s)}", "right": f"{BASE}.{_column(base, b)}"} for s, b in pairs]
    return {"table": scope.source.table, "alias": SCOPE, "on": on, "relationship": cardinality}


def _relationship(catalog: Catalog, namespace: str, base: str, scope: str) -> Relationship:
    """The one relationship joining ``base`` and ``scope``; none or several is refused, never guessed."""
    found = [r for r in catalog.relationships(namespace) if {r.from_dataset, r.to_dataset} == {base, scope}]
    if len(found) != 1:
        raise ModelError(SCHEMA_VALIDATION, f"{len(found)} relationships join {base} and {scope}; need exactly one")
    return found[0]


def _dimensions(
    catalog: Catalog, namespace: str, entity: Entity, base: Dataset
) -> tuple[dict[str, str], dict[str, Any]]:
    """Entity dimensions: base fields on ``m``; a related dataset's field through its one many-to-one join."""
    dimensions: dict[str, str] = {}
    joins: dict[str, Any] = {}
    aliases: dict[str, str] = {}
    for ref in entity.dimensions:
        dataset_name, _, field_name = ref.partition(".")
        if field_name in dimensions:
            raise ModelError(SCHEMA_VALIDATION, f"dimension name {field_name!r} is declared on two datasets")
        if dataset_name == base.name:
            dimensions[field_name] = f"{BASE}.{_column(base, field_name)}"
            continue
        other = catalog.get_dataset(namespace, dataset_name)
        rel = _relationship(catalog, namespace, base.name, other.name)
        if rel.demoted:
            raise ModelError(SCHEMA_VALIDATION, f"{ref} is reached over demoted relationship {rel.name!r}")
        if (rel.from_dataset, rel.to_dataset) != (base.name, other.name):
            raise ModelError(SCHEMA_VALIDATION, f"{ref} is not many-to-one from {base.name}")
        alias = aliases.setdefault(other.name, f"d{len(aliases) + 1}")
        on = [
            {"left": f"{alias}.{_column(other, t)}", "right": f"{BASE}.{_column(base, f)}"}
            for f, t in zip(rel.from_columns, rel.to_columns, strict=True)
        ]
        cardinality = "one_to_one" if rel.cardinality == "ONE_TO_ONE" else "many_to_one"
        dimensions[field_name] = f"{alias}.{_column(other, field_name)}"
        joins[field_name] = {"table": other.source.table, "alias": alias, "on": on, "relationship": cardinality}
    return dimensions, joins


def _filter(comparison: Any, alias: str, scope: Dataset) -> dict[str, Any]:
    value = comparison.value
    return {
        "column": f"{alias}.{_column(scope, comparison.field)}",
        "op": comparison.op.lower(),
        "param": value.name if isinstance(value, Param) else None,
        "value": value.value if isinstance(value, Literal) else None,
    }


def _parameter(p: Any, class_names: dict[str, str]) -> dict[str, Any]:
    return {
        "name": p.name,
        "type": p.type,
        "default": None if p.default is None else str(p.default),
        "minimum": p.minimum,
        "maximum": p.maximum,
        "allowed_values": list(p.allowed_values),
        "entity_class": class_names.get(p.entity_class or "", p.entity_class or ""),
    }


def _measures(catalog: Catalog, namespace: str, segment: Segment, aliases: dict[str, tuple[str, Dataset]]) -> list[Any]:
    out = []
    for metric in catalog.metrics(namespace):
        if not isinstance(metric.measure, AggMeasure) or segment.segment_id not in {
            f.segment_id for f in metric.filters
        }:
            continue
        dataset_name, _, field_name = metric.measure.field.partition(".")
        if dataset_name not in aliases:
            # A metric over a dataset this fragment does not join (revenue on orders filtered by a customer
            # segment) cannot be one of its measures; failing here would also fail the segment's members read.
            continue
        if metric.measure.agg not in _FRAGMENT_AGG:
            raise ModelError(
                UNSUPPORTED_CAPABILITY,
                f"metric {metric.name!r} ({metric.measure.agg}) filters on segment {segment.name!r}; "
                "the SQL fragment route does not carry that aggregate",
            )
        alias, dataset = aliases[dataset_name]
        out.append(
            {
                "name": metric.name,
                "agg": _FRAGMENT_AGG[metric.measure.agg],
                "column": f"{alias}.{_column(dataset, field_name)}",
            }
        )
    return out


def compile_fragment(
    catalog: Catalog, namespace: str, segment_id: str, class_names: dict[str, str] | None = None
) -> tuple[str, FragmentSpec]:
    """Compile one stored SQL segment (with its entity, relationship and metrics) to (source table, FragmentSpec)."""
    segment = catalog.get_segment(namespace, segment_id)
    if not isinstance(segment.body, SqlBody):
        raise ModelError(SCHEMA_VALIDATION, "only SQL segments compile to the SQL fragment route")
    entity = _entity_for(catalog, namespace, segment)
    if not isinstance(entity.identity, SqlKeyIdentity):
        raise ModelError(SCHEMA_VALIDATION, "only SQL_KEY entities compile to the SQL fragment route")
    base = catalog.get_dataset(namespace, entity.identity.dataset)
    scope = base if segment.scope.dataset is None else catalog.get_dataset(namespace, segment.scope.dataset)
    joins = (
        []
        if scope.name == base.name
        else [_join(_relationship(catalog, namespace, base.name, scope.name), base, scope)]
    )
    alias = BASE if scope.name == base.name else SCOPE
    if len(entity.identity.key) != 1:
        raise ModelError(SCHEMA_VALIDATION, "the fragment route needs a single-column member key")
    dimensions, dimension_joins = _dimensions(catalog, namespace, entity, base)
    spec = {
        "member_key": f"{BASE}.{_column(base, entity.identity.key[0])}",
        "joins": joins,
        "filters": [_filter(c, alias, scope) for c in segment.body.conditions],
        "parameters": [_parameter(p, class_names or {}) for p in segment.parameters],
        "presets": {k: {n: str(v) for n, v in b.items()} for k, b in segment.presets.items()},
        "dimensions": dimensions,
        "dimension_joins": dimension_joins,
        "subject": list(entity.subject),
        "numeric": list(entity.numeric),
        "measures": _measures(catalog, namespace, segment, {base.name: (BASE, base), scope.name: (alias, scope)}),
    }
    return str(base.source.table), FragmentSpec.from_dict(spec)
