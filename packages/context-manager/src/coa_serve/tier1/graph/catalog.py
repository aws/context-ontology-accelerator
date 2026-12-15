# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The governed graph catalog graph Tier 1 binds against.

Read from GetEvaluateCatalog (``GET /namespaces/{ns}/evaluate-metrics/catalog``) with the caller's own token, so
the route authorizes the read, and cached per (namespace, token) for a short TTL. A read that times out, as the first
one on a cold route does, is retried once with a longer bound inside the request's deadline. Segments are decoded by
``coa_common``'s own segment decoder. The binder accepts entity scope, a SPARQL body, an optional
entity parameter with its class, one NUMBER parameter with a declared operator, and a default for any other.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import structlog
from coa_common.governed_model.bodies import SparqlBody
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.segments import Parameter, Segment, decode_segment
from coa_common.governed_model.sparql_text import render_sparql

from ...clients.ttl_cache import TtlLruCache
from ...deadline import Deadline
from ...structured_request import MetricClient

logger = structlog.get_logger(__name__)

CATALOG_TTL_S = 60.0
CATALOG_CACHE_MAX_SIZE = 128
CATALOG_READ_TIMEOUT_S = 5.0
CATALOG_RETRY_TIMEOUT_S = 15.0
CATALOG_RETRY_MIN_S = 1.0
CATALOG_FAILURE_TTL_S = 10.0


@dataclass(frozen=True)
class GraphEntity:
    """An entity a call names, with the dimensions (``dataset.field``) a member count may group by."""

    entity_id: str
    name: str
    dimensions: tuple[str, ...]


@dataclass(frozen=True)
class GraphMetric:
    """A saved metric the binder can name: one aggregate, and the one filter field that takes a class's values."""

    metric_id: str
    name: str
    aggregate: str
    filter_field: str
    value_class: str
    measure: str = ""
    """The local name of the measured field (``score``): the question must name it."""
    entity_id: str = ""
    """The entity whose members the metric aggregates over (metricFilterFields' ``entityId``)."""
    segments: tuple[str, ...] = ()
    """The ids of the segments its definition filters on: readable as part of it under a grant naming it."""


@dataclass(frozen=True)
class GraphSegment:
    """A graph segment the binder can fill: a fixed cohort or one value of a class, and one threshold."""

    segment_id: str
    name: str
    entity: str
    value_parameter: Parameter | None
    threshold_parameter: Parameter
    parameters: tuple[Parameter, ...]
    presets: tuple[str, ...]
    preset_bindings: dict[str, dict[str, Decimal | str]]
    sparql: str
    body: SparqlBody

    @property
    def value_class(self) -> str:
        """The class whose instances the value parameter takes."""
        return (self.value_parameter.entity_class or "") if self.value_parameter else ""

    @property
    def value_name(self) -> str:
        """The variable to read from a parameterized segment's pattern."""
        if self.value_parameter is None:
            raise ValueError("a fixed graph segment has no value variable")
        return self.value_parameter.name


@dataclass(frozen=True)
class GraphCatalog:
    """The namespace's entities and fillable graph segments."""

    entities: tuple[GraphEntity, ...] = ()
    segments: tuple[GraphSegment, ...] = ()
    metrics: tuple[GraphMetric, ...] = ()
    # The segments the caller's allowedMetrics grant lets them evaluate directly; None is every one. The others
    # are read only as part of a permitted metric's definition: for its values and its entity.
    evaluable: frozenset[str] | None = None

    def can_evaluate(self, segment: GraphSegment) -> bool:
        """Whether ``segment`` may be evaluated directly, rather than only as part of a permitted metric."""
        return self.evaluable is None or segment.name in self.evaluable


def parse_catalog(body: Any) -> GraphCatalog:
    """The fillable graph part of a GetEvaluateCatalog body; anything else in it is left out."""
    if not isinstance(body, Mapping):
        return GraphCatalog()
    entities = tuple(e for e in map(_entity, _listed(body, "entities")) if e is not None)
    by_id = {e.entity_id: e for e in entities}
    segments = tuple(s for s in (_segment(d, by_id) for d in _listed(body, "segments")) if s is not None)
    metrics = _metrics(_listed(body, "metrics"), _listed(body, "metricFilterFields"))
    return GraphCatalog(entities, segments, metrics)


_METRIC_AGGREGATES = frozenset({"AVG", "MAX", "MIN"})
_FILTER_KEYS = ("metricId", "entityId", "field", "entityClass")


def _metrics(documents: list[Any], filter_fields: list[Any]) -> tuple[GraphMetric, ...]:
    """Each AVG, MAX or MIN metric with exactly one typed filter field for an entity (metricFilterFields).

    A metric with no entry, or with two filter fields for one entity, is left out; so is every metric of a catalog
    that serves no ``metricFilterFields``, as before.
    """
    entries: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for entry in filter_fields:
        if isinstance(entry, Mapping) and all(isinstance(entry.get(k), str) for k in _FILTER_KEYS):
            entries.setdefault((entry["metricId"], entry["entityId"]), []).append(entry)
    by_id = {d["metricId"]: d for d in documents if isinstance(d, Mapping) and isinstance(d.get("metricId"), str)}
    out = []
    for (metric_id, entity_id), found in entries.items():
        doc = by_id.get(metric_id)
        measure = doc.get("measure") if doc is not None else None
        if len(found) != 1 or not isinstance(measure, Mapping) or measure.get("agg") not in _METRIC_AGGREGATES:
            continue
        measured, name = measure.get("field"), doc.get("name")
        if isinstance(measured, str) and isinstance(name, str):
            field, value_class = found[0]["field"], found[0]["entityClass"]
            local = measured.rsplit(".", 1)[-1]
            out.append(
                GraphMetric(metric_id, name, measure["agg"], field, value_class, local, entity_id, _filtered_on(doc))
            )
    return tuple(out)


def _filtered_on(doc: Mapping[str, Any]) -> tuple[str, ...]:
    filters = doc.get("filters")
    listed = filters if isinstance(filters, list) else []
    return tuple(f["segment"] for f in listed if isinstance(f, Mapping) and isinstance(f.get("segment"), str))


def _listed(body: Mapping[str, Any], key: str) -> list[Any]:
    value = body.get(key)
    return value if isinstance(value, list) else []


def _entity(doc: Any) -> GraphEntity | None:
    if not isinstance(doc, Mapping):
        return None
    entity_id, name, dimensions = doc.get("entityId"), doc.get("name"), doc.get("dimensions")
    if not (isinstance(entity_id, str) and isinstance(name, str) and isinstance(dimensions, list)):
        return None
    return GraphEntity(entity_id, name, tuple(d for d in dimensions if isinstance(d, str)))


def _segment(doc: Any, entities: Mapping[str, GraphEntity]) -> GraphSegment | None:
    if not isinstance(doc, Mapping) or not isinstance(doc.get("segmentId"), str):
        return None
    definition = dict(doc)
    definition.pop("segmentId", None)
    definition.pop("entity", None)
    try:
        segment = decode_segment(definition, doc["segmentId"])
    except ModelError as e:
        logger.info("graph_tier1_segment_skipped", segment_id=doc["segmentId"], reason=e.code)
        return None
    entity = entities.get(segment.scope.entity_id or "")
    filled = _fillable(segment.parameters)
    if entity is None or filled is None or not isinstance(segment.body, SparqlBody):
        return None
    return GraphSegment(
        segment_id=segment.segment_id,
        name=segment.name,
        entity=entity.name,
        value_parameter=filled[0],
        threshold_parameter=filled[1],
        parameters=segment.parameters,
        presets=_presets(segment),
        preset_bindings=segment.presets,
        sparql=render_sparql(segment.body),
        body=segment.body,
    )


def _fillable(parameters: tuple[Parameter, ...]) -> tuple[Parameter | None, Parameter] | None:
    values = [p for p in parameters if p.type == "entity" and p.entity_class]
    thresholds = [p for p in parameters if p.type == "number" and p.operator]
    others = [p for p in parameters if p not in values and p not in thresholds]
    if len(parameters) == 1 and len(thresholds) == 1 and thresholds[0].default is not None:
        return None, thresholds[0]
    if len(values) != 1 or len(thresholds) != 1 or any(p.default is None for p in others):
        return None
    return values[0], thresholds[0]


def _presets(segment: Segment) -> tuple[str, ...]:
    return tuple(
        f"{name}: " + ", ".join(f"{k}={v}" for k, v in sorted(bindings.items()))
        for name, bindings in sorted(segment.presets.items())
    )


class GraphCatalogReader:
    """GetEvaluateCatalog through the EvaluateMetrics client, parsed and cached per (namespace, caller token)."""

    def __init__(
        self,
        client: MetricClient,
        *,
        ttl_s: float = CATALOG_TTL_S,
        max_size: int = CATALOG_CACHE_MAX_SIZE,
        time_fn: Callable[[], float] = time.monotonic,
        timeout_s: float = CATALOG_READ_TIMEOUT_S,
        retry_timeout_s: float = CATALOG_RETRY_TIMEOUT_S,
    ) -> None:
        """Read through ``client``; ``time_fn`` is injectable for tests."""
        self._client = client
        self._timeout_s = timeout_s
        self._retry_timeout_s = retry_timeout_s
        self._cache: TtlLruCache[tuple[str, str], GraphCatalog] = TtlLruCache(
            ttl_s=ttl_s, max_size=max_size, time_fn=time_fn
        )
        self._failures: TtlLruCache[tuple[str, str], bool] = TtlLruCache(
            ttl_s=CATALOG_FAILURE_TTL_S, max_size=max_size, time_fn=time_fn
        )

    async def read(
        self,
        namespace: str,
        authorization: str,
        deadline: Deadline | None = None,
        profile: Mapping[str, Any] | None = None,
    ) -> GraphCatalog | None:
        """The namespace's graph catalog, or None; endpoint failures are remembered briefly per caller.

        ``profile`` is the caller's resolved roles: the direct transport checks ``readMetric`` on them, on a cache
        hit too (it has no authorizer in front of a call).
        """
        key = (namespace, hashlib.sha256(authorization.encode()).hexdigest())
        if not await self._client.permits(namespace, authorization, profile):
            logger.info("graph_tier1_catalog_refused", namespace=namespace, http_status=403)
            return None
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        if self._failures.get(key):
            return None
        try:
            status, body = await self._fetch(namespace, authorization, deadline, profile)
        except TimeoutError as e:
            logger.warning("graph_tier1_catalog_unreachable", namespace=namespace, error=type(e).__name__)
            self._failures.set(key, True)
            return None
        if status != 200:
            # A server error or a rejected token turns graph Tier 1 off for the request: an operator should see it.
            # A grant or namespace refusal (403, 404) is the caller's own.
            log = logger.warning if status >= 500 or status == 401 else logger.info
            log("graph_tier1_catalog_refused", namespace=namespace, http_status=status)
            if status >= 500:
                self._failures.set(key, True)
            return None
        catalog = parse_catalog(body)
        self._cache.set(key, catalog)
        return catalog

    async def _fetch(
        self, namespace: str, authorization: str, deadline: Deadline | None, profile: Mapping[str, Any] | None
    ) -> tuple[int, Any]:
        """One read, and on a timeout one more with the longer bound; a refusal or a connection error is final."""
        try:
            return await self._client.catalog(namespace, authorization, _bounded(self._timeout_s, deadline), profile)
        except TimeoutError:
            retry_s = _bounded(self._retry_timeout_s, deadline)
            if retry_s < CATALOG_RETRY_MIN_S:
                raise
            logger.info("graph_tier1_catalog_retry", namespace=namespace, timeout_s=retry_s)
            return await self._client.catalog(namespace, authorization, retry_s, profile)


def _bounded(timeout_s: float, deadline: Deadline | None) -> float:
    return timeout_s if deadline is None else min(timeout_s, deadline.remaining_s())
