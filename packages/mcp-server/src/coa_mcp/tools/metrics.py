# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metric authoring tools — get, create, update and validate a metric, and compile a metric call.

Each tool invokes the metric-service Lambda directly with the Smithy operation's own resource, method and body, so
the MCP surface and the REST surface answer the same input identically:

- ``get_metric``       → ``GetMetric``        ``GET  /namespaces/{namespaceId}/metrics/{name}``
- ``create_metric``    → ``CreateMetric``     ``POST /namespaces/{namespaceId}/metrics``
- ``update_metric``    → ``UpdateMetric``     ``PUT  /namespaces/{namespaceId}/metrics/{name}``
- ``validate_metric``  → ``ValidateMetric``   ``POST /namespaces/{namespaceId}/metrics/validate``
- ``compile_metrics``  → ``CompileMetrics``   ``POST /namespaces/{namespaceId}/evaluate-metrics/compile``

Members left unset (``None``) are omitted from the body rather than sent as ``null``, as an SDK generated from the
Smithy models omits them.
"""

from __future__ import annotations

import os
from typing import Any

from coa_common.constants import (
    COMPILE_METRICS_RESOURCE,
    LIST_METRICS_RESOURCE,
    METRIC_RESOURCE,
    METRIC_SERVICE_LAMBDA_ARN_ENV,
    VALIDATE_METRIC_RESOURCE,
)

from ..clients.lambda_client import LambdaClient

METRIC_SERVICE_LAMBDA = os.environ.get(METRIC_SERVICE_LAMBDA_ARN_ENV, "")


class MetricServiceNotConfiguredError(RuntimeError):
    """The MCP runtime names no metric-service Lambda, so no metric tool can run."""


def function_name() -> str:
    """The metric-service Lambda, or a clear configuration error instead of an invoke with an empty name."""
    if not METRIC_SERVICE_LAMBDA:
        raise MetricServiceNotConfiguredError(f"{METRIC_SERVICE_LAMBDA_ARN_ENV} is not configured")
    return METRIC_SERVICE_LAMBDA


def present(members: dict[str, Any]) -> dict[str, Any]:
    """The members that were set: ``None`` means absent on the wire."""
    return {key: value for key, value in members.items() if value is not None}


async def get_metric(
    lambda_client: LambdaClient,
    namespace_id: str,
    name: str,
    bearer_token: str,
    *,
    view: str | None = None,
    authorizer_context: dict | None = None,
) -> dict[str, Any]:
    """``GetMetric``: ``{model}`` for any kind, with ``metric`` beside it for raw SQL; ``view`` is forwarded as is."""
    return await lambda_client.invoke_api(
        function_name=function_name(),
        method="GET",
        resource=METRIC_RESOURCE,
        path_params={"namespaceId": namespace_id, "name": name},
        query_params={"view": view} if view is not None else None,
        bearer_token=bearer_token,
        authorizer_context=authorizer_context,
    )


async def create_metric(
    lambda_client: LambdaClient,
    namespace_id: str,
    definition: dict[str, Any],
    bearer_token: str,
    *,
    authorizer_context: dict | None = None,
) -> dict[str, Any]:
    """``CreateMetric`` (``name`` in ``definition``): ``{metric, warnings}``; ``{model, warnings}`` for a fragment."""
    return await lambda_client.invoke_api(
        function_name=function_name(),
        method="POST",
        resource=LIST_METRICS_RESOURCE,
        path_params={"namespaceId": namespace_id},
        body=present(definition),
        bearer_token=bearer_token,
        authorizer_context=authorizer_context,
    )


async def update_metric(
    lambda_client: LambdaClient,
    namespace_id: str,
    name: str,
    definition: dict[str, Any],
    bearer_token: str,
    *,
    authorizer_context: dict | None = None,
    convert_to_raw_sql: bool = False,
) -> dict[str, Any]:
    """``UpdateMetric``: replace ``name``; ``{metric, warnings}``, or ``{model, warnings}`` for a fragment.

    ``convert_to_raw_sql`` sends ``view=models``, the opt-in that lets a body with no ``fragment`` turn a stored
    fragment metric into raw SQL; without it that body is refused 409 ``kind_mismatch``.
    """
    return await lambda_client.invoke_api(
        function_name=function_name(),
        method="PUT",
        resource=METRIC_RESOURCE,
        path_params={"namespaceId": namespace_id, "name": name},
        query_params={"view": "models"} if convert_to_raw_sql else None,
        body=present(definition),
        bearer_token=bearer_token,
        authorizer_context=authorizer_context,
    )


async def validate_metric(
    lambda_client: LambdaClient,
    namespace_id: str,
    definition: dict[str, Any],
    bearer_token: str,
    *,
    authorizer_context: dict | None = None,
) -> dict[str, Any]:
    """``ValidateMetric``: ``{warnings}`` for ``definition``, nothing persisted (ERROR predicts a rejection)."""
    return await lambda_client.invoke_api(
        function_name=function_name(),
        method="POST",
        resource=VALIDATE_METRIC_RESOURCE,
        path_params={"namespaceId": namespace_id},
        body=present(definition),
        bearer_token=bearer_token,
        authorizer_context=authorizer_context,
    )


async def compile_metrics(
    lambda_client: LambdaClient,
    namespace_id: str,
    call: dict[str, Any],
    bearer_token: str,
    *,
    authorizer_context: dict | None = None,
) -> dict[str, Any]:
    """``CompileMetrics``: the SQL or SPARQL the EvaluateMetrics ``call`` would run, never run; or its refusal."""
    return await lambda_client.invoke_api(
        function_name=function_name(),
        method="POST",
        resource=COMPILE_METRICS_RESOURCE,
        path_params={"namespaceId": namespace_id},
        body=present(call),
        bearer_token=bearer_token,
        authorizer_context=authorizer_context,
    )
