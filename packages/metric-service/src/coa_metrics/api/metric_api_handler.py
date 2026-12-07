# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metric API Lambda — combined handler for all metric CRUD + OSI operations.

Routes:
  POST   /namespaces/{ns}/metrics                  → create
  GET    /namespaces/{ns}/metrics                  → list
  GET    /namespaces/{ns}/metrics/{name}           → get
  PUT    /namespaces/{ns}/metrics/{name}           → update
  DELETE /namespaces/{ns}/metrics/{name}           → delete
  POST   /namespaces/{ns}/metrics/validate         → validate
  POST   /namespaces/{ns}/metrics/import-osi       → import OSI
  GET    /namespaces/{ns}/metrics/export-osi       → export OSI
  POST   /namespaces/{ns}/import-metrics           → import a selected document format
  GET    /namespaces/{ns}/export-metrics           → export a selected document format
  POST   /namespaces/{ns}/evaluate-metrics         → evaluate
  GET    /namespaces/{ns}/evaluate-metrics/catalog → evaluate catalog
  GET    /namespaces/{ns}/segments                 → list segments
  GET    /namespaces/{ns}/segments/{segmentId}     → get segment
  DELETE /namespaces/{ns}/segments/{segmentId}     → delete segment
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import structlog
from coa_common.logging import setup_logging
from coa_common.response import api_response, with_modeled_error_type

from coa_metrics import publication

from .bulk_delete_metrics import handler as bulk_delete_handler
from .create_metric import handler as create_handler
from .delete_metric import handler as delete_handler
from .export_osi import handler as export_osi_handler
from .get_import_job import handler as get_import_job_handler
from .get_metric import handler as get_handler
from .get_osi_upload_url import handler as get_osi_upload_url_handler
from .import_osi import handler as import_osi_handler
from .list_metrics import handler as list_handler
from .update_metric import handler as update_handler
from .validate_metric import handler as validate_handler

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)


Handler = Callable[[dict[str, Any], Any], dict[str, Any]]


@dataclass(frozen=True)
class _Route:
    """The route ``module.name``, imported when a request is routed to it, so main's routes load without its stack."""

    module: str
    name: str

    @property
    def target(self) -> tuple[str, str]:
        """The module and function served (the contract tests read it)."""
        return f"{__package__}.{self.module}", self.name

    def __call__(self, event: dict[str, Any], context: Any) -> dict[str, Any]:
        """Serve the route with the module's handler as it is now."""
        module, name = self.target
        return getattr(importlib.import_module(module), name)(event, context)


def _action_routes() -> dict[tuple[str, str], Handler]:
    """The action routes, keyed by (method, resource suffix), matched before the CRUD routes.

    The generic POST is CreateMetric. For the request's method the first suffix the resource ends with wins, in
    this order ("/import-osi/upload-url" before "/import-osi", "/evaluate-metrics/compile" before CRUD). Built
    per request, so each route is the module's handler as it is when the request is routed.
    """
    return {
        ("GET", "/export-osi"): export_osi_handler,
        ("GET", "/export-metrics"): _Route("export_metrics", "handler"),
        ("GET", "/evaluate-metrics/catalog"): _Route("evaluate_catalog", "handler"),
        ("GET", "/segments"): _Route("segment_discovery", "list_handler"),
        ("GET", "/segments/{segmentId}"): _Route("segment_discovery", "get_handler"),
        ("DELETE", "/segments/{segmentId}"): _Route("segment_delete", "handler"),
        ("POST", "/import-osi/upload-url"): get_osi_upload_url_handler,
        ("POST", "/import-osi"): import_osi_handler,
        ("POST", "/import-metrics"): _Route("import_metrics", "handler"),
        ("POST", "/bulk-delete-metrics"): bulk_delete_handler,
        ("POST", "/evaluate-metrics/compile"): _Route("evaluate_metrics", "compile_handler"),
        ("POST", "/evaluate-metrics"): _Route("evaluate_metrics", "handler"),
        ("POST", "/validate"): validate_handler,
    }


def _action_route(resource: str, http_method: str) -> Handler | None:
    """The action route for ``http_method`` on ``resource``, or None for a CRUD route."""
    route = next(
        (
            found
            for (method, suffix), found in _action_routes().items()
            if method == http_method and resource.endswith(suffix)
        ),
        None,
    )
    if route is None and http_method == "GET" and "/import-jobs/" in resource:
        return get_import_job_handler
    return route


def _crud_route(http_method: str, has_name: bool) -> Handler | None:
    if http_method == "POST":
        return create_handler
    if http_method == "GET":
        return get_handler if has_name else list_handler
    crud: dict[str, Handler] = {"PUT": update_handler, "DELETE": delete_handler}
    return crud.get(http_method) if has_name else None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler — routes by method + path.

    Every answer with a modelled error's status names that shape in ``X-Amzn-ErrorType``, as the data layer does, so a
    generated restJson1 client raises ``ConflictError`` for a 409 ``in_use``, not an error named after its ``code``.
    """
    return with_modeled_error_type(_routed(event, context))


def _routed(event: dict[str, Any], context: Any) -> dict[str, Any]:
    http_method = event.get("httpMethod", "")
    has_name = bool((event.get("pathParameters") or {}).get("name"))
    route = _action_route(event.get("resource", ""), http_method) or _crud_route(http_method, has_name)
    if route is None:
        return api_response(405, {"message": "Method not allowed"}, {"Allow": "GET, POST, PUT, DELETE"})
    with publication.within(context):
        return route(event, context)
