# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Delete Metric Lambda handler.

DELETE /namespaces/{namespaceId}/metrics/{name} → 204 No Content

Removes metric from Neptune, OpenSearch, and emits EventBridge event. Without ``view``, and with ``view=models`` (or its
alias ``model``), a metric of any kind is deleted. ``view=metrics`` deletes as v0.3.11: only a raw SQL metric (one with
a metric-store subject); a metric of another kind is not found and nothing is deleted.
"""

from __future__ import annotations

import os
from typing import Any

import structlog
from coa_common.logging import setup_logging
from coa_common.response import api_response

from coa_metrics import metric_grant, metric_reader, publication
from coa_metrics.api import governed_deletes
from coa_metrics.api.contract import check_metric_name
from coa_metrics.neptune_client import MetricNeptuneClient
from coa_metrics.opensearch_client import MetricOpenSearchClient
from coa_metrics.publication import eventbridge_client as _get_eventbridge

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

_neptune: MetricNeptuneClient | None = None
_opensearch: MetricOpenSearchClient | None = None


def _get_neptune() -> MetricNeptuneClient:
    global _neptune  # noqa: PLW0603
    if _neptune is None:
        _neptune = MetricNeptuneClient()
    return _neptune


def _get_opensearch() -> MetricOpenSearchClient:
    global _opensearch  # noqa: PLW0603
    if _opensearch is None:
        _opensearch = MetricOpenSearchClient()
    return _opensearch


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler for DELETE /namespaces/{ns}/metrics/{name}."""
    namespace = event.get("pathParameters", {}).get("namespaceId", "")
    name = event.get("pathParameters", {}).get("name", "")
    logger.info("delete_metric", namespace=namespace, name=name)

    if not name:
        return api_response(400, {"message": "Metric name is required in path"})
    name_error = check_metric_name(name)
    if name_error:
        return api_response(400, {"message": name_error})
    query_params = event.get("queryStringParameters") or {}
    try:
        model = metric_reader.parse_view(query_params.get("view")).models
    except metric_reader.ViewError as exc:
        return api_response(400, {"message": str(exc)})

    try:
        grant = metric_grant.for_caller(event, namespace, "DeleteMetric")
    except metric_grant.GrantRefusedError as refused:
        return refused.response

    # A metric the grant denies is a missing one: not read, not deleted. A grant by id holds its current name too.
    if not grant.permits(name):
        return api_response(404, {"message": "Metric not found in namespace"})
    neptune = _get_neptune()
    try:
        if model:
            # None also for a sqlStatement envelope whose subject is gone (a v0.3.11 delete after a rollback): no
            # read shows it, yet it holds its name, so the delete below still clears it.
            found = metric_reader.read_one(namespace, name)
            if found is None and not metric_reader.holds_envelope(namespace, name):
                return api_response(404, {"message": "Metric not found in namespace"})
            if found is not None and not grant.permits_object(found.name, found.metric_id):
                return api_response(404, {"message": "Metric not found in namespace"})
        legacy = neptune.get_metric(namespace, name) is not None
        if not (model or legacy):  # view=metrics shows raw SQL metrics only: a hidden metric looks missing
            return api_response(404, {"message": "Metric not found in namespace"})
        # The governed metric of the name goes first; a refusal or a failure leaves both in place. An adopted
        # metric's legacy subject is its governed projection, so it goes with it: the delete happened either way.
        governed = governed_deletes.delete_envelopes(namespace, {name})
        deleted = (legacy and neptune.delete_metric(namespace, name)) or name in governed
    except governed_deletes.GovernedDeleteRefusedError as refused:
        return refused.response
    except Exception:  # the legacy store (a retry finishes a delete the governed half already made)
        logger.exception("legacy_metric_delete_failed", namespace=namespace, name=name)
        return api_response(503, governed_deletes.UNAVAILABLE)
    if not deleted:
        return api_response(404, {"message": "Metric not found in namespace"})

    until = publication.deadline()
    publication.announce(_get_eventbridge(), namespace, [publication.event_entry(namespace, "DELETE", name)], until)
    _get_opensearch().delete_metric_embeddings(namespace, [name], until)
    return api_response(204, {})
