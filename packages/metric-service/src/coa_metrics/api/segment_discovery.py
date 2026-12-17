# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ListSegments and GetSegment: what a caller needs to name a segment in EvaluateMetrics.

GET /namespaces/{namespaceId}/segments              -> 200 {segments, nextToken?}
GET /namespaces/{namespaceId}/segments/{segmentId}  -> 200 {segment} | 404

A description carries the entity the call names, each parameter's type, its bounds and default as
exact strings, allowedValues, entityClass and declared comparison operator, each preset's bound values,
and the segment's absence semantics, read from the governed store. The segment body is not part of it.
"""

from __future__ import annotations

from typing import Any

from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.entities import RdfIriIdentity
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.segments import Segment, SegmentScope, encode_segment

from coa_metrics import metric_grant
from coa_metrics.api.evaluate_metrics import with_namespace_catalog
from coa_metrics.data_grant import DataGrant

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


def _entity_name(catalog: Catalog, namespace: str, scope: SegmentScope) -> str | None:
    """The entity over the segment's scope: the scoped entity, or the one anchored on the scoped dataset."""
    entities = sorted(catalog.entities(namespace), key=lambda e: e.name)
    if scope.entity_id:
        return next((e.name for e in entities if e.entity_id == scope.entity_id), None)
    if scope.dataset is None:
        return None
    dataset = catalog.get_dataset(namespace, scope.dataset)
    for entity in entities:
        identity = entity.identity
        anchor = identity.class_iri if isinstance(identity, RdfIriIdentity) else identity.dataset
        if anchor in (dataset.name, dataset.source.graph_class):
            return entity.name
    return None


def describe(catalog: Catalog, namespace: str, segment: Segment) -> dict[str, Any]:
    """The SegmentDescription of ``segment``."""
    stored = encode_segment(segment)
    out: dict[str, Any] = {"segmentId": segment.segment_id, "name": segment.name, "revision": segment.revision}
    entity = _entity_name(catalog, namespace, segment.scope)
    if entity is not None:
        out["entity"] = entity
    out["parameters"] = stored["parameters"]
    out["presets"] = [{"name": name, "values": values} for name, values in sorted(stored["presets"].items())]
    if "absence" in stored:
        out["absence"] = stored["absence"]
    if "description" in stored:
        out["description"] = stored["description"]
    if "matching" in stored:
        out["matching"] = stored["matching"]
    return out


def _page(query_params: dict[str, str]) -> tuple[int, int]:
    try:
        limit = min(int(query_params.get("maxResults", DEFAULT_PAGE_SIZE)), MAX_PAGE_SIZE)
    except (ValueError, TypeError):
        limit = DEFAULT_PAGE_SIZE
    try:
        offset = int(query_params.get("nextToken", "0"))
    except (ValueError, TypeError):
        offset = 0
    return max(offset, 0), max(limit, 1)


def list_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """GET /namespaces/{namespaceId}/segments."""
    namespace = (event.get("pathParameters") or {}).get("namespaceId", "")
    offset, limit = _page(event.get("queryStringParameters") or {})
    try:
        grant = metric_grant.for_caller(event, namespace, "ListSegments")
    except metric_grant.GrantRefusedError as refused:
        return refused.response

    def read(catalog: Catalog) -> tuple[int, dict[str, Any]]:
        readable = DataGrant(catalog, namespace, grant.data_profile)
        segments = sorted(
            (s for s in catalog.segments(namespace) if readable.segment_readable(s)), key=lambda s: s.segment_id
        )
        reply: dict[str, Any] = {
            "segments": [describe(catalog, namespace, s) for s in segments[offset : offset + limit]]
        }
        if offset + limit < len(segments):
            reply["nextToken"] = str(offset + limit)
        return 200, reply

    return with_namespace_catalog(namespace, read, grant)


def get_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """GET /namespaces/{namespaceId}/segments/{segmentId}."""
    path_params = event.get("pathParameters") or {}
    namespace, segment_id = path_params.get("namespaceId", ""), path_params.get("segmentId", "")
    try:
        grant = metric_grant.for_caller(event, namespace, "GetSegment")
    except metric_grant.GrantRefusedError as refused:
        return refused.response
    missing = 404, {"message": f"segment {segment_id!r} was not found"}

    def read(catalog: Catalog) -> tuple[int, dict[str, Any]]:
        if segment_id not in catalog.segment_ids(namespace):  # a segment only part of a permitted metric is unlisted
            return missing
        try:
            segment = catalog.get_segment(namespace, segment_id)
        except ModelError:
            return missing
        if not DataGrant(catalog, namespace, grant.data_profile).segment_readable(segment):
            return missing  # hidden by the table and column grant reads as missing
        return 200, {"segment": describe(catalog, namespace, segment)}

    return with_namespace_catalog(namespace, read, grant)
