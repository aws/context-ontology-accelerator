# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""GetEvaluateCatalog: what the Evaluate panel offers, read from the governed store.

GET /namespaces/{namespaceId}/evaluate-metrics/catalog
    -> 200 {entities, segments, metrics[, metricFilterFields]} | 404 | 503

The local API serves the same body from ``catalog_view``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from coa_common import request_validation
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import Dataset
from coa_common.governed_model.entities import Entity, RdfIriIdentity
from coa_common.governed_model.metrics import Metric, encode_metric
from coa_common.governed_model.refusals import ModelError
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
    """The namespace's entities with their dimensions, its segments and its metrics, as stored.

    Only what the caller's table and column grant lets it read is listed (``DataGrant``).
    """
    readable = DataGrant(catalog, namespace, None if grant is None else grant.data_profile)
    entities = {e.entity_id: e for e in catalog.entities(namespace) if readable.entity_readable(e)}
    projected = measure_catalog(catalog, namespace)
    reach = _ReachView({d.name: d for d in catalog.datasets(namespace)}, projected.relationships)
    metrics = [m for m in catalog.metrics(namespace) if readable.metric_readable(m)]
    view: dict[str, Any] = {
        "entities": [
            {
                "entityId": e.entity_id,
                "name": e.name,
                "dimensions": readable.entity_dimensions(e),
            }
            for e in entities.values()
        ],
        "segments": [
            {
                "segmentId": s.segment_id,
                **encode_segment(s),
                **({"entity": member} if (member := _segment_member(s, projected, entities, reach.datasets)) else {}),
            }
            for s in catalog.segments(namespace)
            if readable.segment_readable(s)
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
