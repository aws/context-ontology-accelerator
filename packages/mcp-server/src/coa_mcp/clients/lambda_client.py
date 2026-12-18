# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Lambda client for direct invocation of backend Lambdas.

Builds synthetic API Gateway v1.0 proxy integration events and invokes
backend Lambdas directly, bypassing API Gateway.
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import closing
from uuid import uuid4

import boto3
import structlog
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError

logger = structlog.get_logger(__name__)

_LAMBDA_INVOKE_TIMEOUT_S = int(os.environ.get("LAMBDA_INVOKE_TIMEOUT_S", "30"))
# Above the metric API's longest direct call (its 150 s Lambda timeout): a backend Lambda ends at its own timeout,
# so a read timeout longer than that never makes a call wait longer, while a shorter one would cut an answer off.
_METRIC_LAMBDA_INVOKE_TIMEOUT_S = int(os.environ.get("METRIC_LAMBDA_INVOKE_TIMEOUT_S", "155"))
_EVALUATE_METRICS_RESOURCE = "/namespaces/{namespaceId}/evaluate-metrics"


class LambdaInvokeError(Exception):
    """Raised when Lambda invocation itself fails (function error, timeout, throttle)."""


class LambdaApiError(Exception):
    """Raised when the Lambda returns a non-2xx statusCode in its API GW response."""

    def __init__(self, status_code: int, body: str, message: str = ""):
        """Capture the failing status code and response body."""
        self.status_code = status_code
        self.body = body
        super().__init__(message or f"Lambda returned {status_code}: {body[:200]}")


class LambdaClient:
    """Invoke backend Lambdas with synthetic API Gateway proxy events."""

    def __init__(self, region: str):
        """Initialize two boto3 Lambda clients that differ only in read timeout.

        The default client serves every call; the second, with the longer metric read timeout, serves
        POST evaluate-metrics.
        """
        self._lambda_client = self._make_client(region, _LAMBDA_INVOKE_TIMEOUT_S)
        self._metric_lambda_client = self._make_client(region, _METRIC_LAMBDA_INVOKE_TIMEOUT_S)
        logger.info("lambda_client_initialized", region=region)

    @staticmethod
    def _make_client(region: str, read_timeout: int):
        return boto3.client(
            "lambda",
            region_name=region,
            config=BotoConfig(read_timeout=read_timeout, connect_timeout=5, retries={"total_max_attempts": 1}),
        )

    def _build_event(
        self,
        method: str,
        resource: str,
        path_params: dict,
        query_params: dict | None,
        body: dict | None,
        bearer_token: str,
        authorizer_context: dict | None = None,
    ) -> dict:
        """Build a synthetic API Gateway v1.0 proxy integration event."""
        resolved_path = resource
        for key, value in path_params.items():
            resolved_path = resolved_path.replace(f"{{{key}}}", value)

        request_context: dict = {"stage": "mcp", "requestId": str(uuid4())}
        if authorizer_context:
            request_context["authorizer"] = authorizer_context

        return {
            "httpMethod": method,
            "resource": resource,
            "path": resolved_path,
            "pathParameters": path_params,
            "queryStringParameters": query_params or None,
            "headers": {
                "Authorization": f"Bearer {bearer_token}",
                "Content-Type": "application/json",
            },
            "body": json.dumps(body) if body else None,
            "isBase64Encoded": False,
            "requestContext": request_context,
        }

    def _invoke_sync(self, function_name: str, payload: bytes, *, metric_timeout: bool = False) -> tuple[bool, str]:
        """Invoke Lambda and consume its streaming response on the same worker thread."""
        client = self._metric_lambda_client if metric_timeout else self._lambda_client
        response = client.invoke(
            FunctionName=function_name,
            InvocationType="RequestResponse",
            Payload=payload,
        )
        with closing(response["Payload"]) as stream:
            return "FunctionError" in response, stream.read().decode()

    async def invoke_api(
        self,
        function_name: str,
        method: str,
        resource: str,
        path_params: dict,
        query_params: dict | None = None,
        body: dict | None = None,
        bearer_token: str = "",
        authorizer_context: dict | None = None,
        *,
        discard_success_body: bool = False,
    ) -> dict:
        """Invoke Lambda, parse API GW proxy response, return body as dict.

        Raises LambdaInvokeError when the invocation itself fails and
        LambdaApiError when the Lambda returns a non-2xx status code.
        """
        event = self._build_event(method, resource, path_params, query_params, body, bearer_token, authorizer_context)
        payload = json.dumps(event).encode()

        metric_timeout = method == "POST" and resource == _EVALUATE_METRICS_RESOURCE
        try:
            function_error, response_payload = await asyncio.to_thread(
                self._invoke_sync, function_name, payload, metric_timeout=metric_timeout
            )
        except (ClientError, BotoCoreError) as exc:
            logger.error("lambda_invoke_client_error", function=function_name, error=str(exc))
            raise LambdaInvokeError(f"Lambda invoke failed: {exc}") from exc

        if function_error:
            logger.error(
                "lambda_function_error",
                function=function_name,
                error=response_payload[:500],
            )
            raise LambdaInvokeError(f"Lambda function error: {response_payload[:500]}")

        response_body = json.loads(response_payload)
        status_code = response_body.get("statusCode", 200)

        if status_code >= 400:
            body_str = response_body.get("body", "")
            logger.warning(
                "lambda_api_error",
                function=function_name,
                status=status_code,
                body=body_str[:200],
            )
            raise LambdaApiError(status_code=status_code, body=body_str)

        if discard_success_body and 200 <= status_code < 300:
            return {}

        raw_body = response_body.get("body", "{}")
        if isinstance(raw_body, str):
            return json.loads(raw_body)
        return raw_body
