# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Structured requests: a Playground sample prompt sent as an EvaluateMetrics call.

The optional ``structuredRequest`` member of an invoke body is an EvaluateMetrics call (entity, metrics, segments,
groupBy, filters) for the request's namespace. Serve sends it unchanged to the metric API function with the caller's
own identity and assembles the existing ``QueryResult`` from the function's reply. Serve judges nothing in the call: the
route's validator and engine do (rule 5). Bodies without the member resolve as before.

The one transport is a direct invocation of the metric API function (``metric_lambda_client``), bounded by the
function's own channel budget rather than API Gateway's 29 s integration limit. ``SERVE_TIER1_ROUTE_SECONDS`` caps one
call (130 s unless set); the request's remaining deadline clamps it either way.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Mapping
from typing import Any

import structlog
from coa_common.constants import METRIC_SERVICE_LAMBDA_ARN_ENV

from .exceptions import AccessDeniedError, DataSourceUnavailableError, NamespaceNotFoundError, ServeError
from .identity import display_principal
from .metric_lambda_client import LambdaEvaluateMetricsClient, MetricAccess
from .models import InvokeRequest, InvokeResponse
from .query_preview import is_preview, preview_response
from .response_assembler import ENGINE_LABEL, ResponseAssembler, query_language
from .step_ids import StepId
from .timeouts import env_seconds
from .trace import TraceCollector

__all__ = [
    "ENGINE_LABEL",
    "FIELD",
    "ROUTE_SECONDS_ENV",
    "MetricClient",
    "client_from_env",
    "query_language",
    "refusal_detail",
    "resolve",
    "route_cap_s",
    "structured_call",
]

logger = structlog.get_logger(__name__)

FIELD = "structuredRequest"
ROUTE = "POST /namespaces/{namespaceId}/evaluate-metrics"
ROUTE_SECONDS_ENV = "SERVE_TIER1_ROUTE_SECONDS"
ROUTE_SECONDS = 130.0
"""The route cap unless ``SERVE_TIER1_ROUTE_SECONDS`` sets it: under serve's request cap (200 s) and within the metric
function's channel budget (``METRIC_MCP_BUDGET_S``, 140 s). The deployment (infra/lib/utils/metric-timeouts.ts) sets
the variable only for another value."""
_FUNCTION = re.compile(
    r"^(arn:aws[a-z-]*:lambda:[a-z0-9-]+:\d{12}:function:)?[A-Za-z0-9_-]{1,64}(:[A-Za-z0-9_$-]{1,128})?$"
)
_MAX_MESSAGE = 500


class UnauthenticatedError(ServeError):
    """No caller bearer token to send to the route: nothing is sent."""

    status_code = 401
    error_type = "Unauthorized"


class StructuredRequestsUnavailableError(ServeError):
    """No metric API function is configured for this serve, so structured requests fail closed."""

    status_code = 503
    error_type = "ServiceUnavailable"


class EngineRequestError(ServeError):
    """The route refused the call as malformed (its 400), with the route's own message."""

    status_code = 400
    error_type = "ValidationError"


def structured_call(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The body's EvaluateMetrics call, None when the body has none; a non-object is a ``ValueError``.

    Without a metric API function configured (``METRIC_SERVICE_LAMBDA_ARN`` unset, the default) the member is not read
    at all: the body is answered by the tiers as one without it.
    """
    if not os.environ.get(METRIC_SERVICE_LAMBDA_ARN_ENV, "").strip():
        return None
    if FIELD not in payload or payload[FIELD] is None:
        return None
    call = payload[FIELD]
    if not isinstance(call, dict):
        raise ValueError(f"{FIELD} must be an object")
    return call


def bearer(context: object) -> str | None:
    """The caller's ``Authorization`` header as received, when it is a bearer token."""
    headers = getattr(context, "request_headers", None)
    if not isinstance(headers, dict):
        return None
    value = headers.get("Authorization") or headers.get("authorization") or ""
    return value if isinstance(value, str) and value.startswith("Bearer ") else None


MetricClient = LambdaEvaluateMetricsClient
"""The one transport to the metric service: ``evaluate``, ``compile`` and ``catalog`` answer ``(status, body)``."""


def route_cap_s() -> float:
    """The most one governed call may take: ``SERVE_TIER1_ROUTE_SECONDS``, else 130 s.

    The request's remaining deadline clamps it where it is used; it never lengthens a request.
    """
    return env_seconds(ROUTE_SECONDS_ENV, ROUTE_SECONDS)


def client_from_env(access: MetricAccess | None = None) -> MetricClient:
    """The metric API function configured for this serve; none configured fails closed.

    The client invokes the function named by ``METRIC_SERVICE_LAMBDA_ARN`` (the setting the MCP server reads).
    ``access`` is the route's ``readMetric`` check, which a direct call has no authorizer to make: it is required.
    """
    if os.environ.get("SCL_DISABLE_CEDAR", "").strip().lower() == "true":
        # The direct call has no API Gateway authorizer, so serve's own readMetric check is the only one: without
        # Cedar there is none, and the client is not built.
        logger.error("metric_lambda_refused_cedar_disabled", setting="SCL_DISABLE_CEDAR")
        raise StructuredRequestsUnavailableError("Structured requests are not configured for this serve")
    function = os.environ.get(METRIC_SERVICE_LAMBDA_ARN_ENV, "").strip()
    if not function or not _FUNCTION.match(function):
        logger.error("metric_lambda_function_refused", setting=METRIC_SERVICE_LAMBDA_ARN_ENV, configured=bool(function))
        raise StructuredRequestsUnavailableError("Structured requests are not configured for this serve")
    if access is None:
        logger.error("metric_lambda_without_read_check")
        raise StructuredRequestsUnavailableError("Structured requests are not configured for this serve")
    return LambdaEvaluateMetricsClient(function, access)


def _route_message(body: Any) -> str:
    message = body.get("message") if isinstance(body, dict) else None
    return str(message)[:_MAX_MESSAGE] if message else "The metric engine refused the request"


def _http_error(status: int, body: Any) -> ServeError:
    if status in (401, 403):
        return AccessDeniedError(f"EvaluateMetrics route returned {status}")
    if status == 404:
        return NamespaceNotFoundError(_route_message(body))
    if status == 400:
        return EngineRequestError(_route_message(body))
    return DataSourceUnavailableError("The metric engine is unavailable")


async def _compile_preview(
    client: MetricClient,
    request: InvokeRequest,
    call: dict[str, Any],
    authorization: str,
    trace: TraceCollector,
    timeout_s: float,
    show_sql: bool,
    show_sparql: bool,
) -> InvokeResponse:
    started = time.perf_counter()
    try:
        status, body = await client.compile(request.namespace, call, authorization, timeout_s, request.profile)
    except TimeoutError as exc:
        raise DataSourceUnavailableError("The metric compiler is unavailable") from exc
    if status != 200 or not isinstance(body, dict):
        raise _http_error(status, body)
    query = body.get("query")
    language = body.get("language")
    artifact_valid = "query" not in body or (isinstance(query, str) and bool(query))
    ok = body.get("status") == "ok" and language in ("SQL", "SPARQL") and artifact_valid
    trace.record(StepId.T1_EVALUATE, "success" if ok else "refused", _ms(started), detail={"route": ROUTE + "/compile"})
    if not ok:
        return preview_response(1, trace, reason=body.get("code") or "The metric compiler declined the request.")
    return preview_response(
        1,
        trace,
        sql=query if language == "SQL" and show_sql else None,
        sparql=query if language == "SPARQL" and show_sparql else None,
        confidence=1.0,
    )


async def resolve(
    client: MetricClient,
    request: InvokeRequest,
    call: dict[str, Any],
    authorization: str | None,
    trace: TraceCollector | None = None,
    timeout_s: float | None = None,
    graph_aggregate: bool = False,
    include_sql: bool = False,
    include_sparql: bool = False,
    *,
    allow_preview: bool = True,
) -> InvokeResponse:
    """Answer ``call`` on ``request.namespace`` through the route; every failure is a typed ServeError."""
    trace = trace or TraceCollector()
    if not authorization:
        raise UnauthenticatedError("A bearer token is required for structured requests")
    cap = route_cap_s()
    requested_s = timeout_s
    timeout_s = cap if timeout_s is None else min(timeout_s, cap)
    # What bounds this call: the route cap, the request's remaining time and the budget sent.
    logger.info(
        "governed_call_budget",
        route_cap_s=cap,
        request_remaining_s=None if requested_s is None else round(requested_s, 3),
        budget_s=round(timeout_s, 3),
    )
    if timeout_s < 1:
        raise DataSourceUnavailableError("Insufficient time for the metric route")
    if allow_preview and is_preview(request.options):
        return await _compile_preview(
            client, request, call, authorization, trace, timeout_s, include_sql, include_sparql
        )
    started = time.perf_counter()
    try:
        status, body = await client.evaluate(request.namespace, call, authorization, timeout_s, request.profile)
    except TimeoutError as exc:
        logger.warning("structured_route_unreachable", error=type(exc).__name__)
        trace.record(StepId.T1_EVALUATE, "error", _ms(started), detail={"route": ROUTE, "error": type(exc).__name__})
        raise DataSourceUnavailableError("The metric engine is unavailable") from exc
    detail: dict[str, Any] = {"engine": ENGINE_LABEL, "route": ROUTE, "httpStatus": status}
    if status != 200 or not isinstance(body, dict):
        if status == 400:
            # The route's validator message, which the route returns to this same caller; a 5xx body is not shown.
            detail["message"] = _route_message(body)
        trace.record(StepId.T1_EVALUATE, "error", _ms(started), detail=detail)
        raise _http_error(status, body)
    principal_label = display_principal(request.profile)
    detail |= {"engineStatus": body.get("status"), "answerExecutions": body.get("answerExecutions")}
    refused = body.get("status") == "refused"
    if refused:
        detail |= refusal_detail(body)
    if principal_label:
        detail["principal"] = principal_label  # the call ran with this caller's own token
    trace.record(
        StepId.T1_EVALUATE,
        "refused" if refused else "success",
        _ms(started),
        detail=detail,
        tool_used="coa-evaluate-metrics",
    )
    # include_sql / include_sparql are the orchestrator's artifact gates (opt-in AND viewSource / viewOntology),
    # not the option.
    result = ResponseAssembler().assemble_evaluated(
        namespace=request.namespace,
        call=call,
        answer=body,
        trace=trace,
        include_sql=include_sql,
        include_sparql=include_sparql,
        route=ROUTE,
        graph_aggregate=graph_aggregate,
        principal=principal_label,
    )
    return InvokeResponse(result=result)


def refusal_detail(body: Mapping[str, Any]) -> dict[str, Any]:
    """An engine refusal's code and message, as the route returned them to this caller (the message capped).

    The route answers with the caller's own token, so its refusal says nothing the caller could not read by sending
    the call themselves.
    """
    out: dict[str, Any] = {"refusalCode": str(body.get("code") or "")}
    message = body.get("message")
    if message:
        out["refusalMessage"] = str(message)[:_MAX_MESSAGE]
    return out


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
