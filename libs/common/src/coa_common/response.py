# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared API Gateway Lambda proxy utilities."""

from __future__ import annotations

import calendar
import datetime
import json
import os
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# Returned by get_caller_identity when the event carries no caller identity.
UNKNOWN_CALLER = "unknown"

# The header a Smithy restJson1 client reads first to pick an error's modelled type. Without it the client falls back
# to the body's ``code`` member (which ValidationError and ConflictError carry as a reason, such as ``in_use``) and
# names the error after that reason.
ERROR_TYPE_HEADER = "X-Amzn-ErrorType"

# The common.smithy error shapes the control-plane service models, by the status each is answered with.
MODELED_ERROR_TYPES: dict[int, str] = {
    400: "ValidationError",
    403: "AccessDeniedError",
    404: "NotFoundError",
    409: "ConflictError",
    500: "InternalServerError",
    503: "ServiceUnavailableError",
}


def _get_allowed_origin() -> str:
    origin = os.environ.get("ALLOWED_ORIGIN", "")
    if not origin:
        raise RuntimeError(
            "ALLOWED_ORIGIN environment variable must be set. "
            "This is required for any Lambda that returns HTTP responses."
        )
    return origin


def cors_headers() -> dict[str, str]:
    """CORS headers for an API Gateway proxy response (reads ``ALLOWED_ORIGIN``)."""
    return {
        "Access-Control-Allow-Origin": _get_allowed_origin(),
        "Access-Control-Allow-Headers": "Content-Type,Authorization",
        "Access-Control-Allow-Methods": "GET,POST,PUT,DELETE,OPTIONS",
        # Lets a browser client read the modelled error type on a cross-origin error response.
        "Access-Control-Expose-Headers": "x-amzn-ErrorType",
    }


def security_headers() -> dict[str, str]:
    """The security headers of an API Gateway proxy response.

    API Gateway sends a Lambda proxy response as the Lambda wrote it, so the Lambda writes them. The values are
    ``API_SECURITY_HEADERS`` in ``infra/lib/constants.ts``, which GET /health and the API's own 4XX/5XX answers send.
    """
    return {
        "Strict-Transport-Security": "max-age=63072000; includeSubDomains; preload",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Cache-Control": "no-store",
    }


def api_response(status: int, body: dict, extra_headers: dict | None = None) -> dict[str, Any]:
    """Build an API Gateway proxy response with CORS and security headers; ``extra_headers`` win."""
    headers = {"Content-Type": "application/json", **cors_headers(), **security_headers()}
    if extra_headers:
        headers.update(extra_headers)
    return {"statusCode": status, "headers": headers, "body": json.dumps(body, default=str)}


def modeled_error_headers(status: int) -> dict[str, str]:
    """``X-Amzn-ErrorType`` naming the modelled error shape answered with ``status``; empty for any other status."""
    error_type = MODELED_ERROR_TYPES.get(status)
    return {ERROR_TYPE_HEADER: error_type} if error_type else {}


def with_modeled_error_type(response: dict[str, Any]) -> dict[str, Any]:
    """``response`` with ``X-Amzn-ErrorType`` added when its status is a modelled error's and it names none yet."""
    headers = modeled_error_headers(response.get("statusCode", 0))
    if not headers or ERROR_TYPE_HEADER in (response.get("headers") or {}):
        return response
    return {**response, "headers": {**(response.get("headers") or {}), **headers}}


def iso_to_epoch(value: Any) -> int | Any:
    """Convert an ISO 8601 timestamp string to a Unix epoch integer.

    Returns the value unchanged if it is not a string or cannot be parsed.
    """
    if not isinstance(value, str):
        return value
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return int(calendar.timegm(dt.utctimetuple()))
    except (ValueError, AttributeError):
        return value


def get_caller_identity(event: dict[str, Any]) -> str:
    """Extract the authenticated caller identity from an API Gateway event.

    Resolution order:
    1. Custom Lambda authorizer context (flat keys: email, userId, principalId)
    2. Cognito authorizer claims (email, then sub)
    3. IAM identity (userArn)

    Returns :data:`UNKNOWN_CALLER` (``"unknown"``) if none of the above are present.
    """
    rc = event.get("requestContext", {})
    authorizer = rc.get("authorizer", {})

    caller = authorizer.get("email") or authorizer.get("userId") or authorizer.get("principalId")
    if caller:
        return caller

    claims = authorizer.get("claims", {})
    if claims:
        caller = claims.get("email") or claims.get("sub")
        if caller:
            return caller

    identity = rc.get("identity", {})
    if identity and identity.get("userArn"):
        return identity["userArn"]

    logger.warning("no_caller_identity_in_event")
    return UNKNOWN_CALLER
