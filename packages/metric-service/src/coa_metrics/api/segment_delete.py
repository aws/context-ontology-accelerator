# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""DeleteSegment: delete one governed segment by id.

DELETE /namespaces/{namespaceId}/segments/{segmentId}

A console graph metric is a governed segment with a SPARQL body; SQL segments are deleted the same way. The rules
are governed_object_delete's: a missing id is GetSegment's 404, and so is a segment the caller's allowedMetrics
grant names by neither name nor id; a segment another governed object uses (a metric's filter) is refused
409 ``in_use`` with a fixed generic message that reveals no dependent identities or counts, and nothing is deleted.
"""

from __future__ import annotations

from typing import Any

from coa_common.governed_model.catalog import Catalog

from coa_metrics.api.governed_object_delete import delete_governed_object


def _segment_name(catalog: Catalog, namespace: str, segment_id: str) -> str:
    return str(catalog.get_segment(namespace, segment_id).name)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """DELETE /namespaces/{namespaceId}/segments/{segmentId}."""
    path_params = event.get("pathParameters") or {}
    return delete_governed_object(
        event,
        path_params.get("namespaceId", ""),
        path_params.get("segmentId", ""),
        kind="segment",
        label="segmentId",
        surface="DeleteSegment",
        name_of=_segment_name,
    )
