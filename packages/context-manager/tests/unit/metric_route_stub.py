# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A metric client for tests whose subject is not the transport: the real Lambda client over an in-process route.

``route_client(route)`` is the production ``LambdaEvaluateMetricsClient`` (event building, budgets, reply parsing,
status mapping) invoking a fake function that hands each event to ``route``, an ``httpx``-style handler
(``Request -> Response``), as the metric API behind API Gateway would have answered it. Only the caller's identity step
is replaced: the token a test passes need not be a JWT and no Cedar is asked (``test_metric_lambda_transport`` covers
those), and the token the test sent is put back on the request as ``Authorization``, so a route can still tell callers
apart. The budget the client puts in the body (``timeoutMs``) is moved to the ``X-Test-Budget-Ms`` header, so the body a
route sees is the call the test made; ``request.extensions["timeout"]["read"]`` is the seconds the call was given.
"""

from __future__ import annotations

import io
import json
from collections.abc import Callable, Mapping
from typing import Any

import httpx
from botocore.exceptions import EndpointConnectionError, ReadTimeoutError
from coa_serve.metric_lambda_client import LambdaEvaluateMetricsClient

Route = Callable[[httpx.Request], httpx.Response]

BUDGET_HEADER = "X-Test-Budget-Ms"

FUNCTION = "arn:aws:lambda:us-east-1:111122223333:function:coa-dev-metric-api"
_CONTEXT = {"principalId": "tester", "userId": "tester", "sub": "tester", "email": "tester@example.test"}


class _Access:
    def can_read_metrics(self, namespace: str, profile: Mapping[str, Any]) -> bool:
        return True

    def schema_flags(self, namespace: str, profile: Mapping[str, Any]) -> dict[str, str]:
        return {"canViewSource": "true", "canViewOntology": "true"}


class RouteClient(LambdaEvaluateMetricsClient):
    """The Lambda client, naming its caller from the token as given (see the module docstring)."""

    def __init__(self, route: Route, base_url: str) -> None:
        super().__init__(FUNCTION, _Access(), lambda read_timeout_s: _FakeFunction(self, route, base_url))
        self.authorization = ""
        self.timeout_s = 0.0

    async def _caller(
        self, namespace: str, authorization: str, profile: Mapping[str, Any] | None
    ) -> dict[str, str] | None:
        self.authorization = authorization
        return dict(_CONTEXT)

    async def _invoke(self, method: str, resource: str, namespace: str, context, timeout_s: float, *a: Any, **k: Any):
        self.timeout_s = timeout_s  # what the call was given, as the ``read`` timeout of the request it becomes
        return await super()._invoke(method, resource, namespace, context, timeout_s, *a, **k)


class _FakeFunction:
    def __init__(self, client: RouteClient, route: Route, base_url: str) -> None:
        self._client, self._route, self._base = client, route, base_url.rstrip("/") + "/"

    def invoke(self, FunctionName: str, InvocationType: str, Payload: bytes) -> dict[str, Any]:  # noqa: N803
        event = json.loads(Payload)
        url = self._base + event["path"].lstrip("/")
        headers = {"Authorization": self._client.authorization}
        body = event["body"] or ""
        if body:
            call = json.loads(body)
            if "timeoutMs" in call:
                headers[BUDGET_HEADER] = str(call.pop("timeoutMs"))
            body = json.dumps(call, ensure_ascii=False, separators=(",", ":"))  # as httpx encodes json=
        request = httpx.Request(
            event["httpMethod"],
            url,
            headers=headers,
            content=body.encode(),
            extensions={"timeout": {"read": self._client.timeout_s}},
        )
        try:
            response = self._route(request)
        except httpx.TimeoutException as exc:
            raise ReadTimeoutError(endpoint_url=url) from exc
        except httpx.HTTPError as exc:
            raise EndpointConnectionError(endpoint_url=url) from exc
        proxy = {"statusCode": response.status_code, "body": response.text}
        return {"Payload": io.BytesIO(json.dumps(proxy).encode())}


def route_client(route: Route, base_url: str = "https://metric.example.test/prod/") -> RouteClient:
    """The metric client answering from ``route``; ``base_url`` is the prefix its requests carry."""
    return RouteClient(route, base_url)
