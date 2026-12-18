# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Project the stored governed objects of one namespace onto the metric-read compiler's inputs.

The governed catalog (``coa_common.governed_model``) is the source of truth; this is a
read-only view of its SQL objects, rebuilt from what is stored. A segment's entity is the
entity its scope dataset is, or reaches by one declared relationship. Graph objects and
legacy ``sqlStatement`` metrics have no metric-read form and are left out.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

import structlog
from coa_common.governed_model.bodies import OPS, Param, SqlBody
from coa_common.governed_model.catalog import Catalog, ProbeResult, RelationshipProbe
from coa_common.governed_model.datasets import Dataset as GovernedDataset
from coa_common.governed_model.entities import Entity, SqlKeyIdentity
from coa_common.governed_model.metrics import AggMeasure
from coa_common.governed_model.metrics import Metric as GovernedMetric
from coa_common.governed_model.relationships import Relationship as GovernedRelationship
from coa_common.governed_model.segments import Parameter
from coa_common.governed_model.segments import Segment as GovernedSegment
from coa_common.governed_model.sources import Source

from coa_serve.tier1.measure_probe import PROBED, probe_statement
from coa_serve.tier1.metric_types import (
    Dataset,
    DatasetField,
    DatasetRelationship,
    Filter,
    MandatoryFilter,
    MeasureAgg,
    MeasureCatalog,
    MeasureEntity,
    MetricDefinitionRead,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
    SegmentDefinition,
)

logger = structlog.get_logger(__name__)

SyncExecutor = Callable[[str], Sequence[Mapping[str, object]]]


def _dataset(d: GovernedDataset, source: Source | None) -> Dataset | None:
    if source is None or d.source.table is None or any(f.column not in (None, f.name) for f in d.fields):
        return None  # unregistered, a graph class, or a column alias the compiler does not render
    fields = {
        f.name: DatasetField(
            f.name,
            f.datatype,
            scale=f.scale,
            filterable=f.filterable,
            dimension=f.dimension is not None,
            multi_valued=f.dimension is not None and f.dimension.multi_valued,
            is_time=f.dimension is not None and f.dimension.is_time,
            grains=f.dimension.grains if f.dimension is not None else (),
            default_grain=f.dimension.default_grain if f.dimension is not None else None,
            stored_timezone=f.dimension.stored_timezone if f.dimension is not None else None,
            allowed_values=f.allowed_values,
        )
        for f in d.fields
    }
    return Dataset(d.name, d.source.table, d.primary_key, fields, dialect=source.dialect)


def _entity(e: Entity) -> MeasureEntity | None:
    identity = e.identity
    if not isinstance(identity, SqlKeyIdentity) or len(identity.key) != 1:
        return None
    return MeasureEntity(e.name, identity.dataset, identity.key[0], tuple(e.dimensions))


def _relationship(r: GovernedRelationship) -> DatasetRelationship:
    # A relationship its registration probe demoted is undeclared: compiled as one-to-many.
    cardinality = None if r.demoted else Relationship(r.cardinality.lower())
    return DatasetRelationship(r.name, r.from_dataset, r.to_dataset, r.from_columns, r.to_columns, cardinality)


def _parameter(p: Parameter) -> MetricParameter:
    return MetricParameter(
        p.name,
        ParamType(p.type),
        default=p.default,
        minimum=p.minimum,  # type: ignore[arg-type]  # exact Decimal bounds; compared as Decimal
        maximum=p.maximum,  # type: ignore[arg-type]
        allowed_values=p.allowed_values,
        entity_class=p.entity_class or "",
    )


def _segment_entity(
    dataset: str, entities: dict[str, MeasureEntity], rels: tuple[DatasetRelationship, ...]
) -> str | None:
    direct = [e.name for e in entities.values() if e.dataset == dataset]
    reached = [
        e.name for e in entities.values() for r in rels if r.from_dataset == dataset and r.to_dataset == e.dataset
    ]
    found = direct or reached
    return found[0] if len(found) == 1 else None


def _segment(
    s: GovernedSegment, entities: dict[str, MeasureEntity], by_id: dict[str, str], rels: tuple[DatasetRelationship, ...]
) -> SegmentDefinition | None:
    if not isinstance(s.body, SqlBody):
        return None
    entity: str | None
    if s.scope.entity_id is not None:
        name = by_id.get(s.scope.entity_id)
        if name is None:
            return None
        dataset, entity = entities[name].dataset, name
    else:
        dataset = s.scope.dataset or ""
        entity = _segment_entity(dataset, entities, rels)
    declared = {p.name: Op[OPS[p.operator]] for p in s.parameters if p.operator is not None}
    filters = tuple(
        Filter(
            f"{dataset}.{c.field}",
            # The parameter's declared operator is the comparison; registration keeps it equal.
            declared.get(c.value.name, Op[c.op]) if isinstance(c.value, Param) else Op[c.op],
            param=c.value.name if isinstance(c.value, Param) else None,
            value=None if isinstance(c.value, Param) else c.value.value,
        )
        for c in s.body.conditions
    )
    parameters = {p.name: _parameter(p) for p in s.parameters}
    presets: dict[str, dict[str, object]] = {phrase: dict(values) for phrase, values in s.presets.items()}
    return SegmentDefinition(s.name, dataset, entity, filters, parameters, presets)


def _metric(m: GovernedMetric, segment_names: dict[str, str]) -> MetricDefinitionRead | None:
    if not isinstance(m.measure, AggMeasure) or m.dataset is None:
        return None
    filters = tuple(MandatoryFilter(segment_names.get(f.segment_id, f.segment_id), dict(f.values)) for f in m.filters)
    return MetricDefinitionRead(
        m.name,
        m.dataset,
        MeasureAgg(m.measure.agg.lower()),
        m.measure.field,
        filters=filters,
        allowed_dimensions=m.allowed_dimensions,
        scale=m.scale,
        grain=m.grain,
        time_dimension=m.time_dimension,
        default_time_grain=m.default_time_grain,
        # Without a declared timezone a time read refuses, never assumes UTC.
        timezone=m.timezone,
        time_semantics=m.time_semantics,
        allowed_filters=m.allowed_filters,
    )


def _segments(
    catalog: Catalog,
    namespace: str,
    entities: dict[str, MeasureEntity],
    by_id: dict[str, str],
    rels: tuple[DatasetRelationship, ...],
) -> tuple[dict[str, SegmentDefinition], dict[str, str]]:
    """Segments keyed by name, and by segmentId too; a name two segments share is reachable by id only."""
    stored = catalog.segments(namespace)
    names = [s.name for s in stored]
    out: dict[str, SegmentDefinition] = {}
    id_to_key: dict[str, str] = {}
    for s in stored:
        projected = _segment(s, entities, by_id, rels)
        if projected is None:
            continue
        out[s.segment_id] = projected
        key = s.name if names.count(s.name) == 1 else s.segment_id
        out[key] = projected
        id_to_key[s.segment_id] = key
    return out, id_to_key


def measure_catalog(
    catalog: Catalog, namespace: str, *, max_groups: int = 1000, max_segments: int = 8
) -> MeasureCatalog:
    """The compiler's view of ``namespace``, rebuilt from the stored objects."""
    datasets = {
        d.name: p
        for d in catalog.datasets(namespace)
        if (p := _dataset(d, catalog.source(namespace, d.source.data_source_id))) is not None
    }
    stored_entities = catalog.entities(namespace)
    entities = {e.name: ent for e in stored_entities if (ent := _entity(e)) is not None}
    by_id = {e.entity_id: e.name for e in stored_entities if e.name in entities}
    rels = tuple(_relationship(r) for r in catalog.relationships(namespace))
    segments, segment_names = _segments(catalog, namespace, entities, by_id, rels)
    metrics = {m.name: met for m in catalog.metrics(namespace) if (met := _metric(m, segment_names)) is not None}
    return MeasureCatalog(
        entities,
        datasets,
        rels,
        segments,
        metrics,
        max_groups,
        max_segments,
        serves_segment_groups=True,
        serves_param_operators=True,
    )  # limits: the handler's; segmentGroups served since tier1's SQL compiler renders them


class ProbeEngineError(RuntimeError):
    """A registration probe's statement failed in the engine; carries the exception class only."""


def governed_relationship_probe(execute: SyncExecutor) -> RelationshipProbe:
    """The registration probe hook for ``Catalog(relationship_probe=...)``, running the tier1 probe synchronously.

    The candidate's one side must be unique on ``toColumns``; any row back demotes it, and the
    catalog persists the demotion and a warning naming the relationship. A target the projection
    cannot render is not probed and says so in its warning.
    """

    def probe(catalog: Catalog, namespace: str, relationship: GovernedRelationship) -> ProbeResult:
        candidate = _relationship(relationship)
        datasets = measure_catalog(catalog, namespace).datasets
        if candidate.cardinality not in PROBED:
            return ProbeResult()
        if candidate.to_dataset not in datasets:
            # Nothing ran, so the record must not look like a passed probe.
            unprobed = f"{relationship.name}: unprobed, {candidate.to_dataset} is not projectable"
            return ProbeResult(warnings=(unprobed,))
        view = MeasureCatalog({}, datasets, (candidate,), {}, {})
        try:
            failed: bool | None = bool(execute(probe_statement(candidate, view)))
        except Exception as exc:  # noqa: BLE001  any engine failure fails the registration, typed below
            # The class only: the engine's text and traceback can name hosts, ports and users.
            logger.warning("governed_catalog_probe_failed", relationship=relationship.name, error=type(exc).__name__)
            failed = None
        if failed is None:
            # Raised outside the handler, so neither __cause__ nor __context__ keeps the engine's
            # text, which can name hosts, ports and users.
            raise ProbeEngineError("the probe statement failed in the engine")
        return ProbeResult(demoted=failed, warnings=(relationship.name,) if failed else ())

    return probe
