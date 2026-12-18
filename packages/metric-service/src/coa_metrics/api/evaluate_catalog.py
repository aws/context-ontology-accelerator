# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""GetEvaluateCatalog: what the Evaluate panel offers, read from the governed store.

GET /namespaces/{namespaceId}/evaluate-metrics/catalog
    -> 200 {entities, datasets, relationships, segments, metrics[, metricFilterFields]} | 404 | 503

The local API serves the same body from ``catalog_view``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from coa_common import request_validation
from coa_common.governed_model.bodies import Param, SparqlBody, SqlBody
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import Dataset, encode_dataset
from coa_common.governed_model.entities import Entity, RdfIriIdentity, SqlKeyIdentity, encode_entity
from coa_common.governed_model.metrics import Metric, encode_metric
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.relationships import Relationship, encode_relationship
from coa_common.governed_model.segments import Segment, encode_segment
from coa_serve.tier1.governed_catalog import measure_catalog
from coa_serve.tier1.metric_types import DatasetRelationship, MeasureCatalog

from coa_metrics import metric_grant
from coa_metrics.api.evaluate_metrics import catalog_shadow_warnings, with_namespace_catalog
from coa_metrics.api.graph_source import graph_metric_entities
from coa_metrics.api.schema_visibility import visibility_from_event, withhold_catalog_schema
from coa_metrics.data_grant import DataGrant


@dataclass(frozen=True)
class _ReachView:
    datasets: dict[str, Dataset]
    relationships: tuple[DatasetRelationship, ...]


def _segment_member(
    segment: Segment,
    projected: MeasureCatalog,
    entities: dict[str, Entity],
    datasets: dict[str, Dataset],
) -> str | None:
    if segment.scope.entity_id is not None:
        entity = entities.get(segment.scope.entity_id)
        return None if entity is None else entity.name
    sql = projected.segments.get(segment.segment_id)
    if sql is not None:
        return sql.entity if any(e.name == sql.entity for e in entities.values()) else None
    dataset = datasets.get(segment.scope.dataset or "")
    found = [
        e.name
        for e in entities.values()
        if dataset is not None
        and dataset.source.graph_class is not None
        and isinstance(e.identity, RdfIriIdentity)
        and e.identity.class_iri == dataset.source.graph_class
    ]
    return found[0] if len(found) == 1 else None


def _metric_members(
    catalog: Catalog,
    namespace: str,
    metric: Metric,
    projected: MeasureCatalog,
    entities: dict[str, Entity],
    reach: _ReachView,
) -> list[str]:
    if (
        metric.dataset is not None
        and metric.dataset in reach.datasets
        and reach.datasets[metric.dataset].source.graph_class is not None
    ):
        return sorted(
            entities[key].name for key in graph_metric_entities(catalog, namespace, metric) if key in entities
        )
    if metric.dataset is None or metric.name not in projected.metrics:
        return []
    return sorted(
        e.name
        for e in entities.values()
        if e.name in projected.entities
        and request_validation.entity_reach_refusal(reach, metric.dataset, projected.entities[e.name], many_to_one=True)
        is None
    )


def catalog_view(catalog: Catalog, namespace: str, grant: metric_grant.MetricGrant | None = None) -> dict[str, Any]:
    """The namespace's entities, segments and metrics, and the datasets and relationships they read, as stored.

    Only what the caller's table and column grant lets it read is listed (``DataGrant``). The datasets, relationships
    and each entity's identity and matching words are what serve's Tier 1 matcher reads to shape a question over the
    segments, the same for a SQL and a graph catalog. Only the datasets and relationships the listed entities, segments
    and metrics read are listed, so the view shows no schema behind objects the grant hides.
    """
    readable = DataGrant(catalog, namespace, None if grant is None else grant.data_profile)
    entities = {e.entity_id: e for e in catalog.entities(namespace) if readable.entity_readable(e)}
    projected = measure_catalog(catalog, namespace)
    reach = _ReachView({d.name: d for d in catalog.datasets(namespace)}, projected.relationships)
    segments = [s for s in catalog.segments(namespace) if readable.segment_readable(s)]
    metrics = [m for m in catalog.metrics(namespace) if readable.metric_readable(m)]
    datasets, relationships = _read_by(catalog, namespace, list(entities.values()), segments, metrics, readable)
    view: dict[str, Any] = {
        "entities": [_entity(e, readable.entity_dimensions(e)) for e in entities.values()],
        "datasets": [_dataset(d, readable) for d in datasets],
        "relationships": [encode_relationship(r) for r in relationships],
        "segments": [
            {
                "segmentId": s.segment_id,
                **encode_segment(s),
                **({"entity": member} if (member := _segment_member(s, projected, entities, reach.datasets)) else {}),
            }
            for s in segments
        ],
        "metrics": [
            {
                "metricId": m.metric_id,
                **encode_metric(m),
                "entities": _metric_members(catalog, namespace, m, projected, entities, reach),
            }
            for m in metrics
        ],
    }
    fields = _metric_filter_fields(catalog, namespace, metrics)
    if fields:
        view["metricFilterFields"] = fields
    warnings = catalog_shadow_warnings(catalog, namespace, grant)
    if warnings:
        view["warnings"] = warnings
    return view


def _entity(entity: Entity, dimensions: list[str]) -> dict[str, Any]:
    """The entity as listed: ``dimensions`` are the ones the caller may read.

    ``matching.numeric`` names dimensions (the part after ``dataset.``), so it keeps only the names of a listed
    dimension: a denied dimension's field name is not told here either. Serve skips a numeric name that is no
    dimension of the entity, so nothing it reads is lost. ``matching.subject`` is the words that name the member
    ("members"), authored text rather than schema.
    """
    stored = encode_entity(entity)
    listed = {ref.split(".", 1)[1] for ref in dimensions if "." in ref}
    matching = {**stored["matching"], "numeric": [n for n in stored["matching"]["numeric"] if n in listed]}
    return {
        "entityId": entity.entity_id,
        "name": entity.name,
        "dimensions": dimensions,
        "identity": stored["identity"],
        "matching": matching,
    }


def _dataset(dataset: Dataset, readable: DataGrant) -> dict[str, Any]:
    """The stored dataset with only the fields the caller may read.

    A listed dataset has a readable key (``DataGrant.dataset_listable``), so ``primaryKey`` names only readable fields.
    """
    out = encode_dataset(dataset)
    out["fields"] = [f for f in out["fields"] if readable.field_readable(f"{dataset.name}.{f['name']}")]
    return out


def _read_by(
    catalog: Catalog,
    namespace: str,
    entities: list[Entity],
    segments: list[Segment],
    metrics: list[Metric],
    readable: DataGrant,
) -> tuple[list[Dataset], list[Relationship]]:
    """The datasets and relationships the listed objects read, in catalog order.

    A dataset is read by an entity (its member dataset, its dimensions), a segment (its scope) or a metric (its
    dataset, its measure, filter and dimension fields). A relationship is read when both its ends are, or when a
    listed graph segment's pattern walks its predicate (then its ends are read too). A SQL segment's entity
    parameter reads the lookup dataset its compared field names a member of (a relationship from that field): Tier 1
    reads the parameter's values and labels there, as it reads a graph class's members. A dataset the caller's grant
    cannot read, or whose primary key it may not read, is left out (``DataGrant.dataset_listable``), and so is every
    relationship to it; a relationship is also left out when a column it joins on is one the caller may not read.
    """
    all_datasets = catalog.datasets(namespace)
    read: set[str] = set()
    for e in entities:
        if isinstance(e.identity, SqlKeyIdentity):
            read.add(e.identity.dataset)
        elif isinstance(e.identity, RdfIriIdentity):
            read.update(d.name for d in all_datasets if d.source.graph_class == e.identity.class_iri)
        read.update(ref.split(".", 1)[0] for ref in e.dimensions)
    for s in segments:
        if s.scope.dataset:
            read.add(s.scope.dataset)
    for m in metrics:
        if m.dataset:
            read.add(m.dataset)
        refs = (getattr(m.measure, "field", None), m.time_dimension, *m.allowed_dimensions, *m.allowed_filters)
        read.update(r.split(".", 1)[0] for r in refs if isinstance(r, str) and "." in r)
    walked = {t.p for s in segments if isinstance(s.body, SparqlBody) for t in s.body.pattern}
    all_relationships = catalog.relationships(namespace)
    entity_datasets = {
        e.entity_id: e.identity.dataset for e in catalog.entities(namespace) if isinstance(e.identity, SqlKeyIdentity)
    }
    for s in segments:
        scope = s.scope.dataset or entity_datasets.get(s.scope.entity_id or "")
        if not isinstance(s.body, SqlBody) or not scope:
            continue
        entity_params = {p.name for p in s.parameters if p.type == "entity"}
        compared = {
            c.field
            for c in s.body.conditions
            if isinstance(c.value, Param) and c.value.name in entity_params and c.op in ("EQ", "=")
        }
        for r in all_relationships:
            if r.from_dataset == scope and tuple(r.from_columns) in {(f,) for f in compared}:
                read.add(r.to_dataset)
    for r in all_relationships:  # the walked ones first: their ends may be what another relationship joins
        if r.graph is not None and str(r.graph.predicate) in walked:
            read.update((r.from_dataset, r.to_dataset))
    read &= {d.name for d in all_datasets if readable.dataset_listable(d)}
    relationships = [
        r
        for r in all_relationships
        if r.from_dataset in read and r.to_dataset in read and readable.relationship_readable(r)
    ]
    return [d for d in all_datasets if d.name in read], relationships


def _metric_filter_fields(catalog: Catalog, namespace: str, metrics: list[Metric]) -> list[dict[str, str]]:
    """Each graph metric's filter fields that declare their values' class, per entity it aggregates over.

    Serve's graph Tier 1 picks the metric for the question's entity whose filter field takes the recognised value's
    class. A SQL metric is never listed: graph Tier 1 cannot evaluate it.
    """
    out = []
    for metric in metrics:
        entities = graph_metric_entities(catalog, namespace, metric)
        for ref in sorted(metric.allowed_filters) if entities else ():
            try:
                field = catalog.resolve_field(namespace, ref)[1]
            except ModelError:
                continue
            if field.entity_class is not None:
                out += [
                    {
                        "metricId": metric.metric_id,
                        "entityId": e,
                        "field": ref,
                        "entityClass": field.entity_class,
                    }
                    for e in entities
                ]
    return out


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """GET /namespaces/{namespaceId}/evaluate-metrics/catalog."""
    namespace = (event.get("pathParameters") or {}).get("namespaceId", "")
    try:
        grant = metric_grant.for_caller(event, namespace, "GetEvaluateCatalog")
    except metric_grant.GrantRefusedError as refused:
        return refused.response
    vis = visibility_from_event(event)
    return with_namespace_catalog(
        namespace,
        lambda catalog: (
            200,
            withhold_catalog_schema(
                catalog_view(catalog, namespace, grant),
                vis,
                graph_metric_ids(catalog, namespace),
            ),
        ),
        grant,
    )


def graph_metric_ids(catalog: Catalog, namespace: str) -> frozenset[str]:
    """The metrics over a graph dataset: their aggregate's field names graph schema, not a table's column."""
    graph_datasets = {d.name for d in catalog.datasets(namespace) if d.source.graph_class is not None}
    return frozenset(m.metric_id for m in catalog.metrics(namespace) if m.dataset in graph_datasets)
