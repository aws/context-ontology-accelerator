# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Structured requests: a Playground sample prompt sent as an EvaluateMetrics call.

The optional ``structuredRequest`` member of an invoke body is an EvaluateMetrics call (entity, metrics, segments,
groupBy, filters) for the request's namespace. Serve sends it unchanged to the deployed EvaluateMetrics route with the
caller's own bearer token and assembles the existing ``QueryResult`` from the route's reply. Serve judges nothing in
the call: the route's validator and engine do (rule 5). Bodies without the member resolve as before.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx
import structlog
from coa_common.settings import QUERY_BUDGET_HEADER, query_integration_timeout_s

from .exceptions import AccessDeniedError, DataSourceUnavailableError, NamespaceNotFoundError, ServeError
from .identity import display_principal
from .models import InvokeRequest, InvokeResponse
from .query_preview import is_preview, preview_response
from .response_assembler import ENGINE_LABEL, ResponseAssembler, query_language
from .step_ids import StepId
from .trace import TraceCollector

__all__ = [
    "API_URL_ENV",
    "ENGINE_LABEL",
    "FIELD",
    "EvaluateMetricsClient",
    "client_from_env",
    "query_language",
    "resolve",
    "structured_call",
]

logger = structlog.get_logger(__name__)

FIELD = "structuredRequest"
API_URL_ENV = "COA_EVALUATE_API_URL"
ROUTE = "POST /namespaces/{namespaceId}/evaluate-metrics"
_EXECUTE_API_HOST = re.compile(r"^[a-z0-9]+\.execute-api\.[a-z]{2}(-[a-z]+)+-\d\.amazonaws\.com$")
_HTTP_GRACE_S = 1.0
_MAX_MESSAGE = 500


class UnauthenticatedError(ServeError):
    """No caller bearer token to send to the route: nothing is sent."""

    status_code = 401
    error_type = "Unauthorized"


class StructuredRequestsUnavailableError(ServeError):
    """No EvaluateMetrics route is configured for this serve, so structured requests fail closed."""

    status_code = 503
    error_type = "ServiceUnavailable"


class EngineRequestError(ServeError):
    """The route refused the call as malformed (its 400), with the route's own message."""

    status_code = 400
    error_type = "ValidationError"


def structured_call(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The body's EvaluateMetrics call, None when the body has none; a non-object is a ``ValueError``.

    Without an EvaluateMetrics route configured (``COA_EVALUATE_API_URL`` unset, the default) the member is not read
    at all: the body is answered by the tiers as one without it.
    """
    if not os.environ.get(API_URL_ENV, "").strip():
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


class EvaluateMetricsClient:
    """The deployed EvaluateMetrics routes, called with the caller's own token."""

    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Call the route under ``base_url`` (the API's stage URL)."""
        self._base_url = base_url.rstrip("/") + "/"
        self._transport = transport

    async def evaluate(
        self, namespace: str, call: dict[str, Any], authorization: str, timeout_s: float
    ) -> tuple[int, Any]:
        """POST the call; the route's HTTP status and its JSON body (None when it is not JSON)."""
        url = f"{self._base_url}namespaces/{namespace}/evaluate-metrics"
        async with httpx.AsyncClient(transport=self._transport, timeout=timeout_s) as client:
            body = call
            headers = {"Authorization": authorization}
            budget_ms = int(timeout_s * 1000)
            if budget_ms < query_integration_timeout_s() * 1000:
                headers[QUERY_BUDGET_HEADER] = str(budget_ms)
                requested = call.get("timeoutMs", budget_ms)
                if type(requested) is int:
                    body = {**call, "timeoutMs": min(requested, budget_ms)}
            async with asyncio.timeout(timeout_s):
                response = await client.post(url, json=body, headers=headers)
        return _reply(response)

    async def compile(
        self, namespace: str, call: dict[str, Any], authorization: str, timeout_s: float
    ) -> tuple[int, Any]:
        """CompileMetrics uses the caller's token and accepts no execution timeout in the body."""
        url = f"{self._base_url}namespaces/{namespace}/evaluate-metrics/compile"
        body = {k: v for k, v in call.items() if k != "timeoutMs"}
        headers = {"Authorization": authorization}
        if timeout_s < query_integration_timeout_s():
            headers[QUERY_BUDGET_HEADER] = str(int(timeout_s * 1000))
        async with (
            httpx.AsyncClient(transport=self._transport, timeout=timeout_s) as client,
            asyncio.timeout(timeout_s),
        ):
            response = await client.post(url, json=body, headers=headers)
        return _reply(response)

    async def catalog(self, namespace: str, authorization: str, timeout_s: float) -> tuple[int, Any]:
        """GET what EvaluateMetrics offers on the namespace (GetEvaluateCatalog); the status and its JSON body."""
        url = f"{self._base_url}namespaces/{namespace}/evaluate-metrics/catalog"
        async with httpx.AsyncClient(transport=self._transport, timeout=timeout_s) as client:
            response = await client.get(url, headers={"Authorization": authorization})
        return _reply(response)


def _reply(response: httpx.Response) -> tuple[int, Any]:
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


def client_from_env() -> EvaluateMetricsClient:
    """The route configured for this serve; none configured fails closed."""
    url = os.environ.get(API_URL_ENV, "").strip()
    if not url:
        raise StructuredRequestsUnavailableError("Structured requests are not configured for this serve")
    parts = urlsplit(url)
    if parts.scheme != "https" or not _EXECUTE_API_HOST.match(parts.hostname or "") or parts.port is not None:
        logger.error("structured_route_url_refused", reason="not an https API Gateway execute-api URL")
        raise StructuredRequestsUnavailableError("Structured requests are not configured for this serve")
    return EvaluateMetricsClient(url)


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
    client: EvaluateMetricsClient,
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
        status, body = await client.compile(request.namespace, call, authorization, timeout_s)
    except (TimeoutError, httpx.HTTPError) as exc:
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
    client: EvaluateMetricsClient,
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
    route_timeout = query_integration_timeout_s() + _HTTP_GRACE_S
    timeout_s = route_timeout if timeout_s is None else min(timeout_s, route_timeout)
    if timeout_s < 1:
        raise DataSourceUnavailableError("Insufficient time for the metric route")
    if allow_preview and is_preview(request.options):
        return await _compile_preview(
            client, request, call, authorization, trace, timeout_s, include_sql, include_sparql
        )
    started = time.perf_counter()
    try:
        status, body = await client.evaluate(request.namespace, call, authorization, timeout_s)
    except (TimeoutError, httpx.HTTPError) as exc:
        logger.warning("structured_route_unreachable", error=type(exc).__name__)
        trace.record(StepId.T1_EVALUATE, "error", _ms(started), detail={"route": ROUTE, "error": type(exc).__name__})
        raise DataSourceUnavailableError("The metric engine is unavailable") from exc
    detail: dict[str, Any] = {"engine": ENGINE_LABEL, "route": ROUTE, "httpStatus": status}
    if status != 200 or not isinstance(body, dict):
        trace.record(StepId.T1_EVALUATE, "error", _ms(started), detail=detail)
        raise _http_error(status, body)
    principal_label = display_principal(request.profile)
    detail |= {"engineStatus": body.get("status"), "answerExecutions": body.get("answerExecutions")}
    if principal_label:
        detail["principal"] = principal_label  # the call ran with this caller's own token
    trace.record(StepId.T1_EVALUATE, "success", _ms(started), detail=detail, tool_used="coa-evaluate-metrics")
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


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
