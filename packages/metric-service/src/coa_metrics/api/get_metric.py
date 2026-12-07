# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Get Metric Lambda handler.

GET /namespaces/{namespaceId}/metrics/{name} → 200 OK

Without ``view``, a metric of any kind as ``{"model": Metric}`` (``metric_reader``), and a raw SQL metric also in main's
shape, ``{"metric": MetricDefinition}``. ``view=models`` (or its alias ``model``) answers ``model`` alone.
``view=metrics`` answers as v0.3.11: ``metric`` for a raw SQL metric; a metric of another kind is not found.
"""

from __future__ import annotations

import os
from typing import Any

import structlog
from coa_common.logging import setup_logging
from coa_common.response import api_response

from coa_metrics import metric_grant, metric_reader
from coa_metrics.api.contract import check_metric_name
from coa_metrics.api.create_metric import _metric_to_dict
from coa_metrics.api.schema_visibility import visibility_from_event, withhold_metric_schema
from coa_metrics.neptune_client import MetricNeptuneClient

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

_neptune: MetricNeptuneClient | None = None


def _get_neptune() -> MetricNeptuneClient:
    global _neptune  # noqa: PLW0603
    if _neptune is None:
        _neptune = MetricNeptuneClient()
    return _neptune


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler for GET /namespaces/{ns}/metrics/{name}."""
    namespace = event.get("pathParameters", {}).get("namespaceId", "")
    name = event.get("pathParameters", {}).get("name", "")
    logger.info("get_metric", namespace=namespace, name=name)

    if not name:
        return api_response(400, {"message": "Metric name is required"})
    name_error = check_metric_name(name)
    if name_error:
        return api_response(400, {"message": name_error})
    query_params = event.get("queryStringParameters") or {}
    try:
        view = metric_reader.parse_view(query_params.get("view"))
    except metric_reader.ViewError as exc:
        return api_response(400, {"message": str(exc)})

    try:
        grant = metric_grant.for_caller(event, namespace, "GetMetric")
    except metric_grant.GrantRefusedError as refused:
        return refused.response

    vis = visibility_from_event(event)
    if view is not metric_reader.View.METRICS:
        # A grant by id holds the metric's current name too, so a name it denies is not read at all.
        found = metric_reader.read_one(namespace, name) if grant.permits(name) else None
        if found is None or not grant.permits_object(found.name, found.metric_id):
            return api_response(404, {"message": "Metric not found in namespace"})
        restricted = metric_reader.data_grant(namespace, grant.data_profile)
        answer: dict[str, Any] = {}
        if view.metrics and found.definition is not None:
            main = _metric_to_dict(found.definition)
            answer["metric"] = withhold_metric_schema(main, metric_reader.granted_visibility(main, vis, restricted))
        grant_vis = metric_reader.granted_visibility(found.shape, vis, restricted, found.graph)
        answer["model"] = metric_reader.withhold(found.shape, grant_vis, found.graph)
        return api_response(200, answer)

    # A metric the grant denies is not read, exactly as a made-up name the grant does not hold.
    metric = _get_neptune().get_metric(namespace, name) if grant.permits(name) else None
    if metric is None:
        return api_response(404, {"message": "Metric not found in namespace"})

    shown = _metric_to_dict(metric)
    grant_vis = metric_reader.granted_visibility(shown, vis, metric_reader.data_grant(namespace, grant.data_profile))
    return api_response(200, {"metric": withhold_metric_schema(shown, grant_vis)})
