# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The metric-API Lambda transport: how serve's governed Tier 1 reaches EvaluateMetrics and the governed catalog.

Serve invokes the metric API function directly, as the MCP server does, so a call may take what the function allows
(its own channel budget, ``METRIC_MCP_BUDGET_S``) instead of API Gateway's 29 s integration limit. It answers a
``(status, body)`` pair, so ``structured_request.resolve`` and the catalog readers see the route's answer.

Identity and grants. API Gateway's authorizer validates the token, resolves the caller's roles, evaluates Cedar's
``readMetric`` on the namespace and hands the metric service an authorizer context; the metric service reads the
caller's ``allowedMetrics`` grant and the schema-visibility flags from that context. A direct invocation has no
authorizer, so this client does those steps itself, and never with more than the route would give the caller:

- The context is built from the bearer token AgentCore validated before serve ran (never from the request body, which
  a direct caller controls): ``sub``, ``email`` and the group claim, in the shape the authorizer produces. The grant
  read keys on exactly those identifiers. A token without a ``sub`` or an ``email`` (which the route's authorizer
  denies) invokes nothing.
- ``readMetric`` is evaluated here, on the caller's resolved roles, with no fail-open (``MetricAccess``). The
  schema-visibility flags are decided by the same evaluator and fail closed: a right that cannot be decided is withheld.
- Only an identity holding ``lambda:InvokeFunction`` on the function can invoke it with a synthetic context, so the
  function's IAM policy is the trust boundary: serve's role is granted that one function and no other.
"""

from __future__ import annotations

import asyncio
import json
import math
import threading
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from uuid import uuid4

import boto3
import structlog
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError, ConnectTimeoutError, ReadTimeoutError
from coa_authorization.schema_visibility import SchemaVisibility, to_authorizer_flags
from coa_common.constants import COMPILE_METRICS_RESOURCE, EVALUATE_CATALOG_RESOURCE, EVALUATE_METRICS_RESOURCE

from .auth import TokenClaims
from .tier2.cedar_authorizer import CedarAuthorizer
from .timeouts import env_seconds

__all__ = [
    "DIRECT_STAGE",
    "CedarMetricAccess",
    "LambdaEvaluateMetricsClient",
    "MetricAccess",
    "authorizer_context",
    "boto_client_for",
]

logger = structlog.get_logger(__name__)

DIRECT_STAGE = "mcp"
"""The stage the metric service gives the direct-invocation budget (``evaluate_metrics.channel_budget_s``).

API Gateway always sets its own stage (and an ``apiId``), so a REST call cannot claim it. Holding
``lambda:InvokeFunction`` on the function is what admits a caller to it, and the stage extends only the time a call may
take, never what it may read."""
READ_GRACE_ENV = "SERVE_METRIC_READ_GRACE_SECONDS"
READ_TIMEOUT_GRACE_S = 10.0
"""Seconds past the budget the transport waits (``SERVE_METRIC_READ_GRACE_SECONDS``), so the function's own typed
refusal at the deadline arrives first even after a cold start (about 7 s) in a full-budget call."""
READ_TIMEOUT_BUCKET_S = 30
"""Read timeouts are rounded up to a multiple of this, so a handful of clients serve every call."""
_THROTTLED = frozenset({"TooManyRequestsException", "ThrottlingException", "Throttling"})
_DENIED = {"message": "Access denied"}

ClientFor = Callable[[int], Any]
"""A boto Lambda client whose read timeout is the given number of seconds."""


class MetricAccess(Protocol):
    """What the route's authorizer decides for a caller, decided here for a call that has no authorizer."""

    def can_read_metrics(self, namespace: str, profile: Mapping[str, Any]) -> bool:
        """Whether the caller holds ``readMetric`` on ``namespace`` (False on any failure to decide)."""
        ...

    def schema_flags(self, namespace: str, profile: Mapping[str, Any]) -> dict[str, str]:
        """The ``canViewSource`` / ``canViewOntology`` flags the authorizer adds to a readMetric context."""
        ...


class CedarMetricAccess:
    """``MetricAccess`` from serve's Cedar evaluator: every failure to decide is a denial."""

    def __init__(self, cedar: CedarAuthorizer) -> None:
        """Decide with ``cedar`` (the real evaluator; the opt-out one denies ``readMetric``)."""
        self._cedar = cedar

    def can_read_metrics(self, namespace: str, profile: Mapping[str, Any]) -> bool:
        """``readMetric`` on ``namespace``; never fails open."""
        try:
            return self._cedar.can_read_metrics(namespace=namespace, profile=dict(profile))
        except Exception as exc:  # the read check is a gate: any failure to evaluate it denies
            logger.warning("metric_lambda_read_check_failed", namespace=namespace, error=type(exc).__name__)
            return False

    def schema_flags(self, namespace: str, profile: Mapping[str, Any]) -> dict[str, str]:
        """The schema-visibility flags: a right that cannot be decided is withheld."""
        return to_authorizer_flags(
            SchemaVisibility(
                source=self._right(self._cedar.can_view_source, namespace, profile),
                ontology=self._right(self._cedar.can_view_ontology, namespace, profile),
            )
        )

    @staticmethod
    def _right(check: Callable[..., bool], namespace: str, profile: Mapping[str, Any]) -> bool:
        try:
            return check(namespace=namespace, profile=dict(profile)) is True
        except Exception as exc:
            logger.warning("metric_lambda_schema_check_failed", namespace=namespace, error=type(exc).__name__)
            return False


_CLIENTS: dict[int, Any] = {}
_CLIENTS_LOCK = threading.Lock()


def read_bucket_s(seconds: float) -> int:
    """``seconds`` rounded up to the next multiple of 30 (30, 60, ... 180, ...): the read timeout a call uses."""
    return max(1, math.ceil(seconds / READ_TIMEOUT_BUCKET_S)) * READ_TIMEOUT_BUCKET_S


def boto_client_for(read_timeout_s: int) -> Any:
    """A Lambda client that waits ``read_timeout_s`` for an answer, and does not retry (a retry reruns the count).

    Built once per timeout (callers pass a bucket, ``read_bucket_s``) on its own session, and safe to call from a
    worker thread: the default boto3 session is not.
    """
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(read_timeout_s)
        if client is None:
            client = boto3.session.Session().client(
                "lambda",
                config=BotoConfig(read_timeout=read_timeout_s, connect_timeout=5, retries={"max_attempts": 1}),
            )
            _CLIENTS[read_timeout_s] = client
        return client


def authorizer_context(authorization: str | None, profile: Mapping[str, Any] | None = None) -> dict[str, str] | None:
    """The authorizer context the route would give this caller, or None when the token does not name one.

    From the validated token: ``sub``, ``email`` (also ``userId``, as the authorizer's principal) and the groups, as
    the authorizer sends them (comma-joined, and complete as a JSON list: ``groupsJson`` is what the grant read uses).
    ``globalRoles`` is the roles serve resolved for the caller. A token without a ``sub`` or an ``email`` has no
    context: the route's authorizer denies it, and the grant read keys on both.
    """
    claims = TokenClaims.from_authorization(authorization or "")
    if claims is None or not claims.user_id or not claims.email.strip():
        return None
    roles = (profile or {}).get("globalRoles")
    email = claims.email.strip()
    return {
        "principalId": email,
        "userId": email,
        "sub": claims.user_id,
        "email": email,
        "groups": ",".join(claims.groups),
        "groupsJson": json.dumps(claims.groups, separators=(",", ":")),
        "globalRoles": ",".join(str(r) for r in roles) if isinstance(roles, list) else "",
    }


class LambdaEvaluateMetricsClient:
    """The metric API Lambda, invoked directly with the caller's identity: ``(status, body)`` as the route answers."""

    def __init__(self, function_name: str, access: MetricAccess, client_for: ClientFor = boto_client_for):
        """Invoke ``function_name`` (a name or ARN); ``access`` is the route's ``readMetric`` check."""
        self._function = function_name
        self._access = access
        self._client_for = client_for

    async def evaluate(
        self,
        namespace: str,
        call: dict[str, Any],
        authorization: str,
        timeout_s: float,
        profile: Mapping[str, Any] | None = None,
    ) -> tuple[int, Any]:
        """EvaluateMetrics for ``call`` with ``timeout_s`` as the callee's budget; the route's status and body."""
        context = await self._caller(namespace, authorization, profile)
        if context is None:
            return 403, _DENIED
        return await self._invoke("POST", EVALUATE_METRICS_RESOURCE, namespace, context, timeout_s, call)

    async def compile(
        self,
        namespace: str,
        call: dict[str, Any],
        authorization: str,
        timeout_s: float,
        profile: Mapping[str, Any] | None = None,
    ) -> tuple[int, Any]:
        """CompileMetrics for ``call``: the statement EvaluateMetrics would run. It accepts no ``timeoutMs``."""
        context = await self._caller(namespace, authorization, profile)
        if context is None:
            return 403, _DENIED
        body = {k: v for k, v in call.items() if k != "timeoutMs"}
        return await self._invoke("POST", COMPILE_METRICS_RESOURCE, namespace, context, timeout_s, body, budget=False)

    async def catalog(
        self, namespace: str, authorization: str, timeout_s: float, profile: Mapping[str, Any] | None = None
    ) -> tuple[int, Any]:
        """GetEvaluateCatalog as the caller; a read that outlives ``timeout_s`` raises ``TimeoutError``."""
        context = await self._caller(namespace, authorization, profile)
        if context is None:
            return 403, _DENIED
        status, body = await self._invoke("GET", EVALUATE_CATALOG_RESOURCE, namespace, context, timeout_s, None)
        if status == 504:
            raise TimeoutError("the catalog read ran out of time")
        return status, body

    async def permits(self, namespace: str, authorization: str, profile: Mapping[str, Any] | None = None) -> bool:
        """Whether this caller may read metrics on ``namespace`` now (the check every call makes, cached or not)."""
        return await self._caller(namespace, authorization, profile) is not None

    async def _caller(
        self, namespace: str, authorization: str, profile: Mapping[str, Any] | None
    ) -> dict[str, str] | None:
        """The authorizer context for a caller who may read metrics on ``namespace``; None otherwise (fail closed)."""
        context = authorizer_context(authorization, profile)
        if context is None:
            logger.warning("metric_lambda_caller_unnamed", namespace=namespace)
            return None
        try:
            # The checks read policies from DynamoDB: off the event loop, as serve's other Cedar calls are.
            decided = await asyncio.to_thread(self._decide, namespace, profile or {})
        except Exception as exc:  # the read check is a gate: any failure to evaluate it denies
            logger.warning("metric_lambda_read_check_failed", namespace=namespace, error=type(exc).__name__)
            return None
        if decided is None:
            logger.info("metric_lambda_read_denied", namespace=namespace)
            return None
        return {**context, **decided}

    def _decide(self, namespace: str, profile: Mapping[str, Any]) -> dict[str, str] | None:
        """The schema flags of a caller holding ``readMetric``; None when they do not."""
        if not self._access.can_read_metrics(namespace, profile):
            return None
        return self._access.schema_flags(namespace, profile)

    async def _invoke(
        self,
        method: str,
        resource: str,
        namespace: str,
        context: dict[str, str],
        timeout_s: float,
        call: dict[str, Any] | None,
        *,
        budget: bool = True,
    ) -> tuple[int, Any]:
        sent = None if call is None else (_with_budget(call, timeout_s) if budget else call)
        event = {
            "httpMethod": method,
            "resource": resource,
            "path": resource.replace("{namespaceId}", namespace),
            "pathParameters": {"namespaceId": namespace},
            "queryStringParameters": None,
            "headers": {"Content-Type": "application/json"},  # the function reads the authorizer context, not the token
            "body": None if sent is None else json.dumps(sent),
            "isBase64Encoded": False,
            "requestContext": {"stage": DIRECT_STAGE, "requestId": str(uuid4()), "authorizer": context},
        }
        read_timeout = read_bucket_s(timeout_s + env_seconds(READ_GRACE_ENV, READ_TIMEOUT_GRACE_S))
        logger.info(
            "metric_lambda_invoke",
            namespace=namespace,
            resource=resource,
            stage=DIRECT_STAGE,
            timeout_s=round(timeout_s, 3),
            timeout_ms_sent=None if sent is None else sent.get("timeoutMs"),
            read_timeout_s=read_timeout,
        )
        payload = json.dumps(event).encode()
        try:
            response = await asyncio.to_thread(self._invoke_sync, read_timeout, payload)
        except (ReadTimeoutError, ConnectTimeoutError):
            logger.warning("metric_lambda_timeout", namespace=namespace, read_timeout_s=read_timeout)
            return 504, None
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            logger.error("metric_lambda_invoke_failed", namespace=namespace, code=code)
            return (429 if code in _THROTTLED else 503), None
        except BotoCoreError as exc:
            logger.error("metric_lambda_invoke_failed", namespace=namespace, error=type(exc).__name__)
            return 503, None
        return _reply(response, namespace)

    def _invoke_sync(self, read_timeout_s: int, payload: bytes) -> Any:
        """Invoke in a worker thread, building the boto client there when its timeout has none yet."""
        return self._client_for(read_timeout_s).invoke(
            FunctionName=self._function, InvocationType="RequestResponse", Payload=payload
        )


def _with_budget(call: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    """The wire body: ``call`` with ``timeoutMs`` the callee's budget (a smaller one the call already has stays)."""
    budget_ms = max(1, int(timeout_s * 1000))
    asked = call.get("timeoutMs")
    if isinstance(asked, int | float) and not isinstance(asked, bool) and 0 < asked < budget_ms:
        budget_ms = int(asked)
    return {**call, "timeoutMs": budget_ms}


def _reply(response: Mapping[str, Any], namespace: str) -> tuple[int, Any]:
    """The function's API Gateway proxy answer as ``(status, body)``; a function error is a 502."""
    read = getattr(response.get("Payload"), "read", None)
    raw = read() if callable(read) else b""
    if response.get("FunctionError"):
        logger.error("metric_lambda_function_error", namespace=namespace, error=_clip(raw))
        return 502, None
    try:
        proxy = json.loads(raw)
    except ValueError:
        logger.error("metric_lambda_reply_unreadable", namespace=namespace)
        return 502, None
    if not isinstance(proxy, dict):
        return 502, None
    status = proxy.get("statusCode", 200)
    text = proxy.get("body")
    try:
        body = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        body = None
    return (status if isinstance(status, int) else 502), body


def _clip(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")[:300]
