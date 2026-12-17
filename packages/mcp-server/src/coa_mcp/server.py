# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCP Server for Context Ontology Accelerator.

Exposes 7 MCP tools (3 discovery + 4 execution) via Streamable HTTP
on AgentCore Runtime (port 8000, --protocol MCP).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal
from uuid import uuid4

import structlog
from coa_authorization.schema_visibility import (
    VIEW_ONTOLOGY_ACTION,
    VIEW_SOURCE_ACTION,
    SchemaVisibility,
    to_authorizer_flags,
)
from coa_common.constants import (
    DEFAULT_PAGE_SIZE,
    EVALUATE_CATALOG_RESOURCE,
    EVALUATE_METRICS_RESOURCE,
    IMPORT_METRICS_RESOURCE,
    LIST_SEGMENTS_RESOURCE,
    MAX_PAGE_SIZE,
    METRIC_RESOURCE,
    PAGINATION_TOKEN_MAX_LENGTH,
    SEGMENT_RESOURCE,
)
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import Field

from .audit import log_tool_invocation
from .auth.claims import CallerIdentity, ClaimsExtractionError, extract_caller_identity
from .auth.grant_resolver import (
    TOOL_CEDAR_ACTION,
    TOOL_CEDAR_RESOURCE_TYPE,
    GrantResolutionError,
    resolve_grant,
)
from .clients.context_manager import (
    RUNTIME_SESSION_HEADER,
    ContextManagerClient,
    ContextManagerError,
    derive_runtime_session_id,
)
from .clients.lambda_client import LambdaApiError, LambdaClient, LambdaInvokeError
from .config import MCPConfig, metric_write_tools_on
from .contracts import (
    DeleteMetricResourceToolResult,
    DescribeSchemaToolResult,
    GraphTraversalToolResult,
    ListMetricsToolResult,
    ListNamespacesToolResult,
    QueryToolResult,
    RagRetrievalToolResult,
    ResultNormalizationError,
    TranslateSparqlToolResult,
    normalize_describe_schema,
    normalize_graph_traversal,
    normalize_list_metrics,
    normalize_list_namespaces,
    normalize_query,
    normalize_rag_retrieval,
    normalize_translate_sparql,
    semantic_error_result,
    successful_result,
)
from .tools import discovery, execution
from .tools import metrics as metric_tools

logger = structlog.get_logger(__name__)

config = MCPConfig()

mcp = FastMCP(
    name="coa",
    host=config.mcp_host,
    stateless_http=True,
    transport_security=config.transport_security(),
)

_lambda_client: LambdaClient | None = None
_cm_client: ContextManagerClient | None = None


def _get_lambda_client() -> LambdaClient:
    """Lazy-init the Lambda client for discovery tool invocations."""
    global _lambda_client
    if _lambda_client is None:
        _lambda_client = LambdaClient(region=config.aws_region)
    return _lambda_client


def _get_cm_client() -> ContextManagerClient:
    """Lazy-init the Context Manager HTTP client for execution tools.

    Resolves the CM runtime ARN from the CM_RUNTIME_ARN env var (set by CDK
    from SSM at deploy time).
    """
    global _cm_client
    if _cm_client is None:
        cm_arn = os.environ.get("CM_RUNTIME_ARN", "")
        if not cm_arn:
            raise RuntimeError(
                "CM_RUNTIME_ARN env var not set. The MCP stack must pass the Context Manager runtime ARN."
            )
        _cm_client = ContextManagerClient(runtime_arn=cm_arn, region=config.aws_region)
    return _cm_client


async def _resolve_caller_and_profile(
    namespace_id: str,
    ctx: Any = None,
    *,
    cedar_action: str | None = None,
    cedar_resource_type: str = "Namespace",
    require_metric_identity: bool = False,
) -> tuple[CallerIdentity, dict]:
    """Extract caller identity and resolve their data-access profile.

    Args:
        namespace_id: The namespace being accessed.
        ctx: The FastMCP Context object. In AgentCore Runtime with Streamable
            HTTP, the Authorization header is accessible via the underlying
            Starlette request at ctx.request_context.request.headers.
        cedar_action: Cedar action to authorize (e.g., "query", "viewNamespace").
        cedar_resource_type: Cedar resource type the action is authorized on.
        require_metric_identity: Reject local development mode without an
            authenticated identity when resolving metric access.

    Returns:
        (caller, profile_dict) tuple, or raises on auth failure.
    """
    auth_header = None
    if ctx is not None:
        try:
            request = ctx.request_context.request
            if request is not None and hasattr(request, "headers"):
                auth_header = request.headers.get("authorization")
        except (AttributeError, ValueError):
            pass

    if not config.auth_enabled:
        if require_metric_identity:
            raise GrantResolutionError("403: Access denied", status_code=403)
        # Local development mode — no auth
        return CallerIdentity(
            user_id="local-dev",
            agent_id=None,
            namespaces=[],
            roles=["admin"],
            raw_claims={},
        ), {"namespace": namespace_id}

    caller = extract_caller_identity(auth_header)
    grant = await resolve_grant(
        caller, namespace_id, cedar_action=cedar_action, cedar_resource_type=cedar_resource_type
    )
    profile = grant.to_profile_dict()
    profile["idpGroups"] = caller.roles
    if caller.raw_claims.get("email"):
        profile["userId"] = caller.raw_claims["email"]
    return caller, profile


def _schema_right(profile: dict, action: str) -> bool:
    """A schema right (``viewSource`` / ``viewOntology``) decided by ``resolve_grant``.

    Read from the decisions cached on the resolved profile, so no policy is
    reloaded. Absent means withhold (fail closed).
    """
    return (profile.get("schemaVisibility") or {}).get(action) is True


def _caller_can_view_ontology(profile: dict) -> bool:
    """Whether the caller may see ontology schema (``viewOntology``).

    Output-suppression gate for ``translate_sparql`` / ``graph_traversal``,
    which run for a schema-blind ``data-analyst`` (authorized on ``query`` /
    ``traverseGraph``). Defense in depth: serve already withholds these fields.
    """
    return _schema_right(profile, VIEW_ONTOLOGY_ACTION)


# Response keys withheld from a caller lacking ``viewOntology``. Each names an
# all-or-nothing schema-bearing field: the whole field is dropped, with no
# per-value redaction, so no ontology identifier leaks to a schema-blind caller.
# ``trace`` is not listed: serve strips its step details upstream. If serve stops
# doing that, route ``trace`` through ``_withhold_schema_fields`` too.
_TRANSLATE_SPARQL_SCHEMA_KEYS = ("sparqlQuery",)
_GRAPH_TRAVERSAL_SCHEMA_KEYS = ("entities", "relationships")


def _withhold_schema_fields(result: dict, keys: tuple[str, ...]) -> dict:
    """Blank the named schema-bearing keys in a tool result, in place.

    Blanks to ``[]`` or ``""`` instead of deleting so the Smithy output shape is kept.
    """
    for key in keys:
        if key in result:
            result[key] = [] if isinstance(result[key], list) else ""
    return result


def _suppress_schema_unless_viewer(
    result: dict, profile: dict, namespace_id: str, keys: tuple[str, ...], tool: str
) -> dict:
    """Withhold ``keys`` unless the caller holds ``viewOntology``.

    The decision was made with the tool action in ``resolve_grant`` (one policy
    load per call). Each withhold is logged so an operator can tell "withheld by
    policy" from "the tool found nothing".
    """
    if _caller_can_view_ontology(profile):
        return result
    logger.info("schema_fields_withheld", tool=tool, namespace=namespace_id, fields=list(keys))
    return _withhold_schema_fields(result, keys)


def _extract_bearer_token(ctx: Any) -> str:
    """Extract the raw Bearer token from the request context for forwarding.

    Returns empty string if auth is disabled (local dev mode).
    """
    if not config.auth_enabled:
        return ""
    if ctx is None:
        raise ValueError("Bearer token required but request context is None")
    try:
        request = ctx.request_context.request
        if request is not None and hasattr(request, "headers"):
            auth_header = request.headers.get("authorization", "")
            if auth_header.lower().startswith("bearer "):
                return auth_header[7:]
            if auth_header:
                return auth_header
    except (AttributeError, ValueError):
        pass
    raise ValueError("Bearer token extraction failed: no Authorization header found in request")


def _mcp_session_id(ctx: Any) -> str | None:
    """The MCP session of this tool call, from the inbound request headers; ``None`` when both are absent.

    The server is ``stateless_http=True``, so the session is AgentCore's. ``Mcp-Session-Id`` is read first because
    AgentCore routes MCP traffic on it; the inbound ``X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`` (the MCP
    runtime's own session) is the fallback. Behind AgentCore one of them is normally present, so ``None`` (and the
    caller-and-namespace key) is mostly a local or off-platform case.
    """
    if ctx is None:
        return None
    try:
        request = ctx.request_context.request
    except (AttributeError, ValueError):
        return None
    if request is None or not hasattr(request, "headers"):
        return None
    for header in ("mcp-session-id", RUNTIME_SESSION_HEADER.lower()):
        value = (request.headers.get(header) or "").strip()
        if value:
            return value
    return None


def _cm_runtime_session_id(ctx: Any, caller: CallerIdentity, namespace_id: str) -> str:
    """AgentCore runtime session id for this tool call's Context Manager invocation.

    Keyed by the caller and the MCP session (``_mcp_session_id``: ``Mcp-Session-Id``, else the inbound runtime
    session id), so the calls of one MCP session share one warm CM microVM and two users never share one.
    ``SCL_CM_SESSION_SCOPE=caller``, or a request carrying neither header, keys by caller and namespace instead.
    It only selects the microVM: the MCP tools never send the payload ``sessionId`` that keys the CM's
    conversational memory, so each call stays independent. Parallel calls of one MCP session share the microVM;
    the async CM entrypoint serves them, and ``ContextManagerClient.invoke`` retries AgentCore's 409
    RetryableConflictException while a session is provisioned.
    """
    mcp_session_id = _mcp_session_id(ctx) if config.cm_session_scope == "mcp_session" else None
    return derive_runtime_session_id(caller.user_id, mcp_session_id=mcp_session_id, namespace_id=namespace_id)


async def _notify_execution_lifecycle(
    ctx: Context,
    tool: str,
    phase: Literal["started", "finished"],
    correlation_id: str,
) -> None:
    """Emit one best-effort progress and client-log lifecycle pair."""
    message = f"{tool} {phase} (request {correlation_id})"
    logger.info("mcp_execution_lifecycle", tool=tool, phase=phase, correlation_id=correlation_id)

    try:
        await ctx.report_progress(0.0 if phase == "started" else 1.0, message=message)
    except Exception as exc:
        logger.warning(
            "mcp_execution_notification_failed",
            notification="progress",
            tool=tool,
            phase=phase,
            correlation_id=correlation_id,
            error_type=type(exc).__name__,
        )

    try:
        log_method = ctx.info if phase == "started" else ctx.debug
        await log_method(message)
    except Exception as exc:
        logger.warning(
            "mcp_execution_notification_failed",
            notification="client_log",
            tool=tool,
            phase=phase,
            correlation_id=correlation_id,
            error_type=type(exc).__name__,
        )


async def _await_context_manager[ExecutionResult](
    ctx: Context,
    tool: str,
    correlation_id: str,
    operation: Callable[[], Awaitable[ExecutionResult]],
) -> ExecutionResult:
    """Wrap only the Context Manager await with neutral lifecycle notifications."""
    await _notify_execution_lifecycle(ctx, tool, "started", correlation_id)
    try:
        result = await operation()
    except Exception:
        await _notify_execution_lifecycle(ctx, tool, "finished", correlation_id)
        raise
    else:
        await _notify_execution_lifecycle(ctx, tool, "finished", correlation_id)
        return result


def _build_authorizer_context(caller: CallerIdentity, profile: dict) -> dict:
    """Build a synthetic API GW authorizer context for direct Lambda invocations."""
    return {
        "principalId": caller.user_id,
        "userId": caller.user_id,
        "sub": caller.user_id,
        "email": caller.raw_claims.get("email", caller.user_id),
        "groups": ",".join(caller.roles),
        "groupsJson": json.dumps(caller.roles, separators=(",", ":")),
        "globalRoles": ",".join(profile.get("globalRoles", [])),
    }


class ActingAgentNamespaceDiscoveryError(ClaimsExtractionError):
    """An acting-agent identity was asserted on the direct-user-only path."""

    def __init__(self, agent_id: str) -> None:  # noqa: D107
        self.agent_id = agent_id
        super().__init__("Acting-agent namespace discovery is not supported")


class NamespaceRoleResolutionError(Exception):  # noqa: D101
    pass


def _direct_user_namespace_context(caller: CallerIdentity) -> dict:
    """Build the API-compatible namespace-list context for a direct user."""
    asserted_agent_id = caller.raw_claims.get("agent_id") or caller.raw_claims.get("agentIdentity")
    if asserted_agent_id:
        raise ActingAgentNamespaceDiscoveryError(str(asserted_agent_id))
    if not caller.email:
        raise ClaimsExtractionError("Namespace discovery requires a verified email")
    from coa_serve.role_resolver import resolve_profile

    try:
        profile = resolve_profile(user_id=caller.email, email="", groups=caller.roles, namespace="")
    except Exception as exc:
        raise NamespaceRoleResolutionError("Unable to resolve namespace discovery roles") from exc
    return {
        "principalId": caller.email,
        "userId": caller.email,
        "sub": caller.user_id,
        "email": caller.email,
        "groups": ",".join(caller.roles),
        "groupsJson": json.dumps(caller.roles, separators=(",", ":")),
        "globalRoles": ",".join(profile.global_roles),
    }


def _metric_schema_flags(profile: dict) -> dict[str, str]:
    """Schema-visibility flags (``canViewSource`` / ``canViewOntology``) for the metric service.

    The metric service withholds metric SQL, source tables and ontology concepts
    unless these are ``"true"``. This mirrors what the API Gateway authorizer adds
    on ``readMetric`` requests; this path invokes the metric Lambda directly, so
    MCP supplies the same flags, from the decisions cached by ``resolve_grant``.
    """
    return to_authorizer_flags(
        SchemaVisibility(
            source=_schema_right(profile, VIEW_SOURCE_ACTION),
            ontology=_schema_right(profile, VIEW_ONTOLOGY_ACTION),
        )
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def list_namespaces(
    ctx: Context,
    maxResults: Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    nextToken: Annotated[str | None, Field(max_length=PAGINATION_TOKEN_MAX_LENGTH)] = None,
) -> ListNamespacesToolResult:
    """List visible namespaces without selecting, ranking, or recommending one."""
    start = time.perf_counter()
    caller = None
    correlation_id = str(uuid4())
    try:
        token = _extract_bearer_token(ctx)
        caller = extract_caller_identity(f"Bearer {token}" if token else None)
        authz_ctx = _direct_user_namespace_context(caller)
        result = await discovery.list_namespaces(
            _get_lambda_client(),
            token,
            max_results=maxResults,
            next_token=nextToken,
            authorizer_context=authz_ctx,
        )
        log_tool_invocation(
            caller,
            "list_namespaces",
            None,
            duration_ms=int((time.perf_counter() - start) * 1000),
            include_agent_identity=False,
        )
        return successful_result(normalize_list_namespaces(result))
    except ActingAgentNamespaceDiscoveryError as exc:
        logger.info(
            "list_namespaces_rejected",
            boundary="acting_agent",
            error_type=type(exc).__name__,
            correlation_id=correlation_id,
        )
        if caller:
            log_tool_invocation(
                caller,
                "list_namespaces",
                None,
                success=False,
                error="acting_agent",
                include_agent_identity=False,
                asserted_agent_id=exc.agent_id,
            )
        return semantic_error_result("AUTHENTICATION_REQUIRED", correlation_id=correlation_id)
    except ClaimsExtractionError as exc:
        logger.info(
            "list_namespaces_rejected",
            boundary="authentication",
            error_type=type(exc).__name__,
            correlation_id=correlation_id,
        )
        if caller:
            log_tool_invocation(
                caller,
                "list_namespaces",
                None,
                success=False,
                error="authentication",
                include_agent_identity=False,
            )
        return semantic_error_result("AUTHENTICATION_REQUIRED", correlation_id=correlation_id)
    except LambdaApiError as exc:
        logger.warning(
            "list_namespaces_lambda_api_failed",
            boundary="lambda_api",
            error_type=type(exc).__name__,
            status=exc.status_code,
            correlation_id=correlation_id,
        )
        if caller:
            log_tool_invocation(
                caller,
                "list_namespaces",
                None,
                success=False,
                error="lambda_api",
                include_agent_identity=False,
            )
        if exc.status_code == 400:
            return semantic_error_result("INVALID_REQUEST", correlation_id=correlation_id)
        return semantic_error_result("SERVICE_UNAVAILABLE", correlation_id=correlation_id)
    except NamespaceRoleResolutionError as exc:
        logger.warning(
            "list_namespaces_role_resolution_failed",
            boundary="role_resolution",
            error_type=type(exc).__name__,
            correlation_id=correlation_id,
        )
        if caller:
            log_tool_invocation(
                caller,
                "list_namespaces",
                None,
                success=False,
                error="role_resolution",
                include_agent_identity=False,
            )
        return semantic_error_result("SERVICE_UNAVAILABLE", correlation_id=correlation_id)
    except LambdaInvokeError as exc:
        logger.warning(
            "list_namespaces_lambda_invoke_failed",
            boundary="lambda_invoke",
            error_type=type(exc).__name__,
            correlation_id=correlation_id,
        )
        if caller:
            log_tool_invocation(
                caller,
                "list_namespaces",
                None,
                success=False,
                error="lambda_invoke",
                include_agent_identity=False,
            )
        return semantic_error_result("SERVICE_UNAVAILABLE", correlation_id=correlation_id)
    except Exception as exc:
        logger.exception(
            "list_namespaces_failed",
            boundary="tool_handler",
            error_type=type(exc).__name__,
            correlation_id=correlation_id,
        )
        if caller:
            log_tool_invocation(
                caller,
                "list_namespaces",
                None,
                success=False,
                error="tool_handler",
                include_agent_identity=False,
            )
        return semantic_error_result("INTERNAL_ERROR", correlation_id=correlation_id)


@mcp.tool()
async def list_metrics(
    ctx: Context,
    namespaceId: str,
    maxResults: int = 100,
    nextToken: str | None = None,
    view: str | None = None,
) -> ListMetricsToolResult:
    """List governed metric definitions in the namespace.

    Returns metric summaries including name, description, dimensions, and synonyms.
    Use this tool FIRST to discover what metrics are available before querying.
    A metric's ``label`` is for display only; queries should use the metric ``name`` or its synonyms.

    This is a read-only, lightweight lookup — no LLM calls, no SQL execution.

    The Smithy ``ListMetrics`` operation declares a ``status`` filter, but the
    metric-service backend does not yet honour it. Rather than accept ``status``
    here and silently return an unfiltered list (which the caller would read as
    filtered), the parameter is intentionally not exposed until the backend can
    apply it.

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        namespaceId: The namespace to list metrics for.
        maxResults: Maximum number of metrics to return (default 100, max 200).
        nextToken: Continuation token from a prior response. When present the
            call resumes where that response left off; matches the Smithy
            ``ListMetrics`` input shape.
        view: Leave out to list every kind: ``models`` holds every metric as ``Metric`` (``kind`` is ``raw``,
            ``fragment`` or ``aggregate``) and ``metrics`` the raw SQL ones among them in their original shape.
            ``"models"`` answers ``models`` alone; ``"metrics"`` answers raw SQL metrics alone, as COA v0.3.11.
            ``"model"`` is accepted as ``"models"``.

    Returns:
        JSON with ``models`` and ``metrics`` (one of them with ``view``); ``nextToken`` when the backend paginated:
        pass it back with the same ``view``. A page can hold fewer raw SQL metrics than ``maxResults``. Same
        envelope as ``GET /namespaces/{id}/metrics`` on the metric-service surface, so the two paths are drop-in
        interchangeable.
    """
    start = time.perf_counter()
    caller = None
    try:
        caller, profile = await _resolve_caller_and_profile(
            namespaceId,
            ctx,
            cedar_action=TOOL_CEDAR_ACTION["list_metrics"],
            cedar_resource_type=TOOL_CEDAR_RESOURCE_TYPE["list_metrics"],
            require_metric_identity=True,
        )
        token = _extract_bearer_token(ctx)
        lc = _get_lambda_client()
        # Local dev: no authorizer context. The metric API then finds no caller to read the
        # metric grant for and refuses list_metrics (403); give local dev an identity to list.
        authz_ctx = None
        if caller.user_id != "local-dev":
            authz_ctx = _build_authorizer_context(caller, profile)
            authz_ctx.update(_metric_schema_flags(profile))
        result = await discovery.list_metrics(
            lc,
            namespaceId,
            token,
            max_results=maxResults,
            next_token=nextToken,
            view=view,
            authorizer_context=authz_ctx,
        )
        duration_ms = int((time.perf_counter() - start) * 1000)
        if caller:
            log_tool_invocation(caller, "list_metrics", namespaceId, duration_ms=duration_ms)
        return successful_result(normalize_list_metrics(result))

    except ClaimsExtractionError as e:
        if caller:
            log_tool_invocation(caller, "list_metrics", namespaceId, success=False, error=str(e))
        logger.info(
            "list_metrics_rejected", namespace=namespaceId, boundary="authentication", error_type=type(e).__name__
        )
        return semantic_error_result("AUTHENTICATION_REQUIRED")
    except GrantResolutionError as e:
        if caller:
            log_tool_invocation(caller, "list_metrics", namespaceId, success=False, error=str(e))
        logger.info(
            "list_metrics_rejected", namespace=namespaceId, boundary="authorization", error_type=type(e).__name__
        )
        return semantic_error_result("SERVICE_UNAVAILABLE" if e.status_code >= 500 else "NAMESPACE_UNAVAILABLE")
    except LambdaApiError as e:
        if caller:
            log_tool_invocation(caller, "list_metrics", namespaceId, success=False, error=str(e))
        logger.warning(
            "list_metrics_lambda_api_failed",
            namespace=namespaceId,
            boundary="lambda_api",
            error_type=type(e).__name__,
            status=e.status_code,
        )
        return semantic_error_result("NAMESPACE_UNAVAILABLE" if e.status_code in (403, 404) else "SERVICE_UNAVAILABLE")
    except LambdaInvokeError as e:
        if caller:
            log_tool_invocation(caller, "list_metrics", namespaceId, success=False, error=str(e))
        logger.warning(
            "list_metrics_lambda_invoke_failed",
            namespace=namespaceId,
            boundary="lambda_invoke",
            error_type=type(e).__name__,
        )
        return semantic_error_result("SERVICE_UNAVAILABLE")
    except Exception as e:
        logger.exception(
            "list_metrics_failed",
            namespace=namespaceId,
            boundary="tool_handler",
            error_type=type(e).__name__,
        )
        if caller:
            log_tool_invocation(caller, "list_metrics", namespaceId, success=False, error=str(e))
        return semantic_error_result("INTERNAL_ERROR")


@mcp.tool()
async def describe_schema(
    ctx: Context,
    namespaceId: str,
    maxResults: int = 100,
    includeProperties: bool = True,
    classFilter: str | None = None,
) -> DescribeSchemaToolResult:
    """Describe available ontology classes, properties, and data source tables.

    Returns the schema structure of the namespace — classes, their properties,
    and connected data sources. Use this tool to understand what data is
    available and how entities are related before querying. Classes mapped to
    tables (queryable through SQL) are listed first, then the rest by label;
    classFilter (an exact class IRI, or an IRI namespace ending in # or /) is
    applied before maxResults, so matching classes are not crowded out by the page limit.

    This is a read-only, lightweight lookup — no LLM calls, no SQL execution.

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        namespaceId: The namespace to describe.
        maxResults: Maximum number of classes to return (default 100, max 500).
        includeProperties: Whether to include properties for each class (default True).
        classFilter: Optional class URI or prefix to restrict the response to a
            single class or subtree. Matches the Smithy ``DescribeSchema`` input.

    Returns:
        JSON with ``classes`` array and ``ontologyVersion``. Same envelope as
        ``GET /namespaces/{namespaceId}/schema`` on the data-layer surface.
    """
    start = time.perf_counter()
    caller = None
    try:
        caller, profile = await _resolve_caller_and_profile(
            namespaceId, ctx, cedar_action=TOOL_CEDAR_ACTION["describe_schema"], require_metric_identity=True
        )
        token = _extract_bearer_token(ctx)
        lc = _get_lambda_client()
        authz_ctx = _build_authorizer_context(caller, profile) if caller.user_id != "local-dev" else None
        result = await discovery.describe_schema(
            lc,
            namespaceId,
            token,
            max_results=maxResults,
            include_properties=includeProperties,
            class_filter=classFilter,
            authorizer_context=authz_ctx,
        )
        duration_ms = int((time.perf_counter() - start) * 1000)
        if caller:
            log_tool_invocation(caller, "describe_schema", namespaceId, duration_ms=duration_ms)
        return successful_result(normalize_describe_schema(result))

    except ClaimsExtractionError as e:
        if caller:
            log_tool_invocation(caller, "describe_schema", namespaceId, success=False, error=str(e))
        logger.info(
            "describe_schema_rejected",
            namespace=namespaceId,
            boundary="authentication",
            error_type=type(e).__name__,
        )
        return semantic_error_result("AUTHENTICATION_REQUIRED")
    except GrantResolutionError as e:
        if caller:
            log_tool_invocation(caller, "describe_schema", namespaceId, success=False, error=str(e))
        logger.info(
            "describe_schema_rejected",
            namespace=namespaceId,
            boundary="authorization",
            error_type=type(e).__name__,
        )
        return semantic_error_result("SERVICE_UNAVAILABLE" if e.status_code >= 500 else "NAMESPACE_UNAVAILABLE")
    except LambdaApiError as e:
        if caller:
            log_tool_invocation(caller, "describe_schema", namespaceId, success=False, error=str(e))
        logger.warning(
            "describe_schema_lambda_api_failed",
            namespace=namespaceId,
            boundary="lambda_api",
            error_type=type(e).__name__,
            status=e.status_code,
        )
        return semantic_error_result("NAMESPACE_UNAVAILABLE" if e.status_code in (403, 404) else "SERVICE_UNAVAILABLE")
    except LambdaInvokeError as e:
        if caller:
            log_tool_invocation(caller, "describe_schema", namespaceId, success=False, error=str(e))
        logger.warning(
            "describe_schema_lambda_invoke_failed",
            namespace=namespaceId,
            boundary="lambda_invoke",
            error_type=type(e).__name__,
        )
        return semantic_error_result("SERVICE_UNAVAILABLE")
    except Exception as e:
        logger.exception(
            "describe_schema_failed",
            namespace=namespaceId,
            boundary="tool_handler",
            error_type=type(e).__name__,
        )
        if caller:
            log_tool_invocation(caller, "describe_schema", namespaceId, success=False, error=str(e))
        return semantic_error_result("INTERNAL_ERROR")


# ── Execution Tools ───────────────────────────────────────────────────


# Typed as a Literal, not ``str``, so FastMCP publishes the accepted values in the
# tool's JSON schema and rejects anything else before this handler runs. That matters
# more here than on the REST edge: MCP callers are LLM agents, which are the callers
# most likely to invent a plausible-looking value. Serve treats an unrecognised
# strategy as "no pin" and silently runs DEFAULT_STRATEGY, so an unvalidated typo
# would return the cheap fallback chain while the agent believed it had selected an
# engine. Mirrors the Smithy ``QueryStrategy`` enum and ``StrategyOption``; parity tests
# guard the copies (context-manager test_strategy.py and test_strategy_client_parity.py).
QueryStrategyLiteral = Literal[
    "best",
    "ontop",
    "nl_to_sql",
    "ontop_first",
    "nl_to_sql_first",
    "deep-reasoning",
    "nl_to_sparql",
]


# What the ``query`` tool does when ``includeDebugInfo`` is omitted or ``null``.
_INCLUDE_DEBUG_INFO_DEFAULT = True


@mcp.tool()
async def query(
    ctx: Context,
    query: str,
    namespaceId: str,
    execute: bool | None = None,
    tierOverride: int | None = None,
    mode: str | None = None,
    strategy: QueryStrategyLiteral | None = None,
    dimensions: list[dict] | None = None,
    includeSupporting: bool = True,
    # Strict, so "no" or 0 cannot be misread. ``null`` means the default, for clients that send it.
    includeDebugInfo: Annotated[bool | None, Field(strict=True)] = _INCLUDE_DEBUG_INFO_DEFAULT,
    maxResults: int = 1000,
    timeoutMs: int | None = None,
    nameCatalog: bool | None = None,
    allowClarification: bool | None = None,
    answersClarification: dict | None = None,
    sessionId: str | None = None,
    startSession: bool = False,
) -> QueryToolResult:
    """End-to-end natural language query with tiered resolution.

    Resolves the query through the full pipeline:
    - Tier 1: Deterministic metric lookup (confidence=1.0, no LLM)
    - Tier 2: Ontology-guided SPARQL→SQL translation
    - Tier 3: Agentic fallback with parallel retrieval and LLM synthesis

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        query: Natural-language question (e.g., "What is monthly revenue by region?").
        namespaceId: The namespace to query against.
        execute: Set to ``False`` with ``tierOverride=1`` to preview a metric
            query. With ``includeDebugInfo``, callers with schema access can
            see the generated SQL or SPARQL.
        tierOverride: Pin resolution to a specific tier (1, 2, or 3), bypassing
            automatic routing. Omit for auto.
        mode: Execution mode — ``standard`` (single-shot) or ``deep-reasoning``
            (multi-step reasoning loop; higher recall, much slower). Absent = the
            serve deployment default.
        strategy: Which Tier-2 engine answers a structured query — ``best``,
            ``ontop``, ``nl_to_sql``, ``ontop_first``, ``nl_to_sql_first``,
            ``deep-reasoning`` or ``nl_to_sparql`` (a graph source, when the
            deployment turns that strategy on). Absent = the serve default
            (``nl_to_sql_first``).
            A DIFFERENT axis from ``mode``: ``mode`` decides whether the whole
            T1→T2→T3 cascade is replaced by the Tier-3 reasoning loop, this decides
            which engine answers within Tier 2. Ignored when the resolved tier is
            not 2. An explicit value is never overridden by automatic tier gating.
        dimensions: Dimension filters constraining the query. Each entry is a
            ``{name, value}`` object matching ``DimensionFilter``.
        includeSupporting: Whether to include supporting document chunks (default True).
        includeDebugInfo: Requests the generated SQL (``queryUsed``) and SPARQL
            (``sparqlGenerated``). Default True, as in the Playground; ``null``
            means the default. Serve returns the SQL to a caller holding
            ``viewSource`` and the SPARQL to one holding ``viewOntology``, and
            omits each field the caller lacks the right for. Send ``false`` to
            leave both out. Must be a JSON boolean or ``null``.
        maxResults: Maximum result rows (default 1000, max 10000).
        nameCatalog: Optionally enable broader stored-label checks on the native
            graph strategy. Omit to use the deployment setting, off by default.
            Explicit ``False`` disables these additional reads.
        timeoutMs: Optional caller budget in milliseconds. When supplied, the
            Context Manager clamps the request deadline to ``min(transport,
            timeoutMs)`` so a caller can ask for a shorter, graceful return
            instead of the full transport budget. Must be an integer from 1 to
            the MCP transport timeout in milliseconds (120000 by default, set
            by ``CM_INVOKE_TIMEOUT_S``); any other value is rejected with a
            tool error.
        allowClarification: Whether the result may be a follow-up question instead
            of an answer (default true). Set false when no person can answer one:
            an ambiguous question is then answered on its most likely meaning, and
            the answer says which meaning it used. A routed call (the default) may
            return one; a pinned call (``mode: "deep-reasoning"``, ``tierOverride``
            or ``startTier``) never does, and nor does a deployment with routing
            turned off.
        answersClarification: Marks this call as a reply to an earlier result's
            ``clarification``: ``{"id": <clarificationId>}`` with ``query`` set to
            the chosen option's ``query``, or ``{"id": ..., "text": <own answer>}``
            with ``query`` set to the original question. A reply never gets
            another clarification.
        sessionId: Pass back the ``sessionId`` from a previous result to continue
            that conversation; the server then resolves follow-ups ("What about
            Fresno County?") against the earlier turns. Must be the identifier a
            previous call returned (a string of up to 128
            ``[a-zA-Z0-9][a-zA-Z0-9_-]*`` characters); any other value is
            rejected with a tool error. A session belongs to the user the token
            represents; the server enforces that ownership.
        startSession: Set true on the first question of a conversation you will
            follow up on: the envelope then carries a new ``sessionId`` to pass back
            on each follow-up. Leave it false (the default) for a standalone
            question: the call stays stateless, nothing of it is stored, and the
            envelope's ``sessionId`` is null. Ignored when ``sessionId`` is set.

    Returns:
        JSON envelope ``{result, requestId, sessionId}`` matching the Smithy
        ``Query`` output — same shape data-layer returns, so identifiers stay
        observable in traces. On a routed call (the default), when the question
        has more than one meaning, ``result.clarification`` holds the follow-up (``clarificationId``,
        ``question`` and two to five ``options``, each with ``id``, ``label`` and
        ``query``) and ``result.synthesizedAnswer`` the same text as prose. A call
        pinned with ``tierOverride`` whose tier finds nothing returns ``state: EMPTY``
        with empty ``result.resultRows``.
    """
    start = time.perf_counter()
    caller = None
    correlation_id = str(uuid4())
    include_debug_info = _INCLUDE_DEBUG_INFO_DEFAULT if includeDebugInfo is None else includeDebugInfo

    def audit(**fields: Any) -> None:
        if caller:
            log_tool_invocation(
                caller,
                "query",
                namespaceId,
                correlation_id=correlation_id,
                include_debug_info=include_debug_info,
                **fields,
            )

    try:
        caller, profile = await _resolve_caller_and_profile(namespaceId, ctx, cedar_action=TOOL_CEDAR_ACTION["query"])
        token = _extract_bearer_token(ctx)
        cm = _get_cm_client()
        result = await _await_context_manager(
            ctx,
            "query",
            correlation_id,
            lambda: execution.execute_query(
                cm,
                query,
                namespaceId,
                profile,
                token,
                execute=execute,
                tier_override=tierOverride,
                mode=mode,
                strategy=strategy,
                dimensions=dimensions,
                include_supporting=includeSupporting,
                include_debug_info=include_debug_info,
                max_results=maxResults,
                timeout_ms=timeoutMs,
                name_catalog=nameCatalog,
                runtime_session_id=_cm_runtime_session_id(ctx, caller, namespaceId),
                allow_clarification=allowClarification,
                answers_clarification=answersClarification,
                session_id=sessionId,
                start_session=startSession,
                request_id=correlation_id,
            ),
        )
        duration_ms = int((time.perf_counter() - start) * 1000)
        audit(duration_ms=duration_ms)
        return successful_result(normalize_query(result))

    except ClaimsExtractionError as e:
        audit(success=False, error=str(e))
        logger.info("query_rejected", namespace=namespaceId, boundary="authentication", error_type=type(e).__name__)
        return semantic_error_result("AUTHENTICATION_REQUIRED", correlation_id=correlation_id)
    except GrantResolutionError as e:
        audit(success=False, error=str(e))
        logger.info("query_rejected", namespace=namespaceId, boundary="authorization", error_type=type(e).__name__)
        return semantic_error_result(
            "SERVICE_UNAVAILABLE" if e.status_code >= 500 else "NAMESPACE_UNAVAILABLE",
            correlation_id=correlation_id,
        )
    except ContextManagerError as e:
        if e.status_code == 404 and e.error_type == "NoResultError":
            # The tier that tierOverride pinned found nothing: an empty answer, not a missing namespace.
            audit(duration_ms=int((time.perf_counter() - start) * 1000))
            return successful_result(
                normalize_query({"result": {"resultRows": []}, "requestId": None, "sessionId": None})
            )
        audit(success=False, error=str(e))
        logger.warning(
            "query_cm_failed",
            namespace=namespaceId,
            boundary="context_manager",
            error_type=type(e).__name__,
            status=e.status_code,
        )
        if e.status_code == 400:
            return semantic_error_result("INVALID_REQUEST", correlation_id=correlation_id)
        if e.status_code == 401:
            return semantic_error_result("AUTHENTICATION_REQUIRED", correlation_id=correlation_id)
        return semantic_error_result(
            "NAMESPACE_UNAVAILABLE" if e.status_code in (403, 404) else "SERVICE_UNAVAILABLE",
            correlation_id=correlation_id,
        )
    except ResultNormalizationError as e:
        audit(success=False, error=str(e))
        logger.exception(
            "query_result_invalid",
            namespace=namespaceId,
            boundary="result_normalization",
            error_type=type(e).__name__,
        )
        return semantic_error_result("INTERNAL_ERROR", correlation_id=correlation_id)
    except execution.RequestValidationError as e:
        audit(success=False, error=str(e))
        logger.info("query_invalid", namespace=namespaceId, boundary="validation", error_type=type(e).__name__)
        return semantic_error_result("INVALID_REQUEST", correlation_id=correlation_id)
    except Exception as e:
        logger.exception("query_failed", namespace=namespaceId, boundary="tool_handler", error_type=type(e).__name__)
        audit(success=False, error=str(e))
        return semantic_error_result("INTERNAL_ERROR", correlation_id=correlation_id)


@mcp.tool()
async def translate_sparql(
    ctx: Context,
    query: str,
    namespaceId: str,
) -> TranslateSparqlToolResult:
    """Translate a natural language query to SPARQL using the published ontology.

    Returns the generated SPARQL query and a confidence score.
    Useful for debugging, previewing what the system will execute, and
    for agents that want to inspect the query plan before execution.

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        query: Natural-language question to translate.
        namespaceId: The namespace (determines which ontology is used).

    Returns:
        JSON ``{sparqlQuery, confidence, trace, ontologyVersion}`` matching
        the Smithy ``TranslateSPARQL`` output.
    """
    start = time.perf_counter()
    caller = None
    correlation_id = str(uuid4())
    try:
        caller, profile = await _resolve_caller_and_profile(
            namespaceId, ctx, cedar_action=TOOL_CEDAR_ACTION["translate_sparql"]
        )
        token = _extract_bearer_token(ctx)
        cm = _get_cm_client()
        result = await _await_context_manager(
            ctx,
            "translate_sparql",
            correlation_id,
            lambda: execution.execute_translate_sparql(
                cm,
                query,
                namespaceId,
                profile,
                token,
                runtime_session_id=_cm_runtime_session_id(ctx, caller, namespaceId),
                request_id=correlation_id,
            ),
        )
        if config.auth_enabled:
            result = _suppress_schema_unless_viewer(
                result, profile, namespaceId, _TRANSLATE_SPARQL_SCHEMA_KEYS, "translate_sparql"
            )
        duration_ms = int((time.perf_counter() - start) * 1000)
        if caller:
            log_tool_invocation(
                caller, "translate_sparql", namespaceId, duration_ms=duration_ms, correlation_id=correlation_id
            )
        return successful_result(normalize_translate_sparql(result))

    except ClaimsExtractionError as e:
        if caller:
            log_tool_invocation(
                caller, "translate_sparql", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.info(
            "translate_sparql_rejected",
            namespace=namespaceId,
            boundary="authentication",
            error_type=type(e).__name__,
        )
        return semantic_error_result("AUTHENTICATION_REQUIRED", correlation_id=correlation_id)
    except GrantResolutionError as e:
        if caller:
            log_tool_invocation(
                caller, "translate_sparql", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.info(
            "translate_sparql_rejected",
            namespace=namespaceId,
            boundary="authorization",
            error_type=type(e).__name__,
        )
        return semantic_error_result(
            "SERVICE_UNAVAILABLE" if e.status_code >= 500 else "NAMESPACE_UNAVAILABLE",
            correlation_id=correlation_id,
        )
    except ContextManagerError as e:
        if caller:
            log_tool_invocation(
                caller, "translate_sparql", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.warning(
            "translate_sparql_cm_failed",
            namespace=namespaceId,
            boundary="context_manager",
            error_type=type(e).__name__,
            status=e.status_code,
        )
        if e.status_code == 400:
            return semantic_error_result("INVALID_REQUEST", correlation_id=correlation_id)
        if e.status_code == 401:
            return semantic_error_result("AUTHENTICATION_REQUIRED", correlation_id=correlation_id)
        return semantic_error_result(
            "NAMESPACE_UNAVAILABLE" if e.status_code in (403, 404) else "SERVICE_UNAVAILABLE",
            correlation_id=correlation_id,
        )
    except ResultNormalizationError as e:
        if caller:
            log_tool_invocation(
                caller, "translate_sparql", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.exception(
            "translate_sparql_result_invalid",
            namespace=namespaceId,
            boundary="result_normalization",
            error_type=type(e).__name__,
        )
        return semantic_error_result("INTERNAL_ERROR", correlation_id=correlation_id)
    except execution.RequestValidationError as e:
        if caller:
            log_tool_invocation(
                caller, "translate_sparql", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.info(
            "translate_sparql_invalid",
            namespace=namespaceId,
            boundary="validation",
            error_type=type(e).__name__,
        )
        return semantic_error_result("INVALID_REQUEST", correlation_id=correlation_id)
    except Exception as e:
        logger.exception(
            "translate_sparql_failed",
            namespace=namespaceId,
            boundary="tool_handler",
            error_type=type(e).__name__,
        )
        if caller:
            log_tool_invocation(
                caller, "translate_sparql", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        return semantic_error_result("INTERNAL_ERROR", correlation_id=correlation_id)


@mcp.tool()
async def rag_retrieval(
    ctx: Context,
    query: str,
    namespaceId: str,
    topK: int = 10,
    minScore: float | None = None,
    sourceFilter: list[str] | None = None,
    entityFilter: list[str] | None = None,
) -> RagRetrievalToolResult:
    """Retrieve semantically similar document chunks from the knowledge base.

    Performs vector similarity search against indexed documents.
    Returns chunks with source attribution and relevance scores.

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        query: Natural-language search query.
        namespaceId: The namespace to search within.
        topK: Maximum number of chunks to return (default 10, max 100).
        minScore: Minimum similarity score threshold (0.0 to 1.0).
        sourceFilter: Not supported yet — leave unset. A non-empty value is
            rejected with an error rather than silently ignored.
        entityFilter: Not supported yet — leave unset. A non-empty value is
            rejected with an error rather than silently ignored.

    Returns:
        JSON ``{chunks, trace, queryEmbeddingModel}`` matching the Smithy
        ``KBSearch`` output.
    """
    start = time.perf_counter()
    caller = None
    correlation_id = str(uuid4())
    try:
        caller, profile = await _resolve_caller_and_profile(
            namespaceId, ctx, cedar_action=TOOL_CEDAR_ACTION["rag_retrieval"]
        )
        token = _extract_bearer_token(ctx)
        cm = _get_cm_client()
        result = await _await_context_manager(
            ctx,
            "rag_retrieval",
            correlation_id,
            lambda: execution.execute_rag_retrieval(
                cm,
                query,
                namespaceId,
                profile,
                token,
                top_k=topK,
                min_score=minScore,
                source_filter=sourceFilter,
                entity_filter=entityFilter,
                runtime_session_id=_cm_runtime_session_id(ctx, caller, namespaceId),
                request_id=correlation_id,
            ),
        )
        duration_ms = int((time.perf_counter() - start) * 1000)
        if caller:
            log_tool_invocation(
                caller, "rag_retrieval", namespaceId, duration_ms=duration_ms, correlation_id=correlation_id
            )
        return successful_result(normalize_rag_retrieval(result))

    except ClaimsExtractionError as e:
        if caller:
            log_tool_invocation(
                caller, "rag_retrieval", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.info(
            "rag_retrieval_rejected",
            namespace=namespaceId,
            boundary="authentication",
            error_type=type(e).__name__,
        )
        return semantic_error_result("AUTHENTICATION_REQUIRED", correlation_id=correlation_id)
    except GrantResolutionError as e:
        if caller:
            log_tool_invocation(
                caller, "rag_retrieval", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.info(
            "rag_retrieval_rejected",
            namespace=namespaceId,
            boundary="authorization",
            error_type=type(e).__name__,
        )
        return semantic_error_result(
            "SERVICE_UNAVAILABLE" if e.status_code >= 500 else "NAMESPACE_UNAVAILABLE",
            correlation_id=correlation_id,
        )
    except ContextManagerError as e:
        if caller:
            log_tool_invocation(
                caller, "rag_retrieval", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.warning(
            "rag_retrieval_cm_failed",
            namespace=namespaceId,
            boundary="context_manager",
            error_type=type(e).__name__,
            status=e.status_code,
        )
        if e.status_code == 400:
            return semantic_error_result("INVALID_REQUEST", correlation_id=correlation_id)
        if e.status_code == 401:
            return semantic_error_result("AUTHENTICATION_REQUIRED", correlation_id=correlation_id)
        return semantic_error_result(
            "NAMESPACE_UNAVAILABLE" if e.status_code in (403, 404) else "SERVICE_UNAVAILABLE",
            correlation_id=correlation_id,
        )
    except ResultNormalizationError as e:
        if caller:
            log_tool_invocation(
                caller, "rag_retrieval", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.exception(
            "rag_retrieval_result_invalid",
            namespace=namespaceId,
            boundary="result_normalization",
            error_type=type(e).__name__,
        )
        return semantic_error_result("INTERNAL_ERROR", correlation_id=correlation_id)
    except execution.RequestValidationError as e:
        if caller:
            log_tool_invocation(
                caller, "rag_retrieval", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.info(
            "rag_retrieval_invalid",
            namespace=namespaceId,
            boundary="validation",
            error_type=type(e).__name__,
        )
        return semantic_error_result("INVALID_REQUEST", correlation_id=correlation_id)
    except Exception as e:
        logger.exception(
            "rag_retrieval_failed",
            namespace=namespaceId,
            boundary="tool_handler",
            error_type=type(e).__name__,
        )
        if caller:
            log_tool_invocation(
                caller, "rag_retrieval", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        return semantic_error_result("INTERNAL_ERROR", correlation_id=correlation_id)


@mcp.tool()
async def graph_traversal(
    ctx: Context,
    startUri: str,
    namespaceId: str,
    maxDepth: int = 2,
    direction: str = "both",
    maxResults: int = 100,
    relationshipFilter: list[str] | None = None,
) -> GraphTraversalToolResult:
    """Traverse the semantic graph for entity relationships and context.

    Starting from a given entity URI, explores relationships up to the
    specified depth. Returns entities and their relationships.

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        startUri: IRI of the entity to start traversal from.
        namespaceId: The namespace to traverse within.
        maxDepth: Maximum traversal depth (default 2, max 5).
        direction: Traversal direction — ``outgoing``, ``incoming``, or ``both`` (default).
        maxResults: Maximum entities to return (default 100, max 1000).
        relationshipFilter: Restrict traversal to these relationship (predicate) IRIs. Omit to follow
            every predicate except rdf:type, rdfs:label and
            https://ontology-workbench.local/vocab#definedBy (class or property to its ontology node);
            name definedBy to follow it.

    Returns:
        JSON ``{entities, relationships, trace}`` matching the Smithy
        ``GraphTraverse`` output.
    """
    start = time.perf_counter()
    caller = None
    correlation_id = str(uuid4())
    try:
        caller, profile = await _resolve_caller_and_profile(
            namespaceId, ctx, cedar_action=TOOL_CEDAR_ACTION["graph_traversal"]
        )
        token = _extract_bearer_token(ctx)
        cm = _get_cm_client()
        result = await _await_context_manager(
            ctx,
            "graph_traversal",
            correlation_id,
            lambda: execution.execute_graph_traversal(
                cm,
                startUri,
                namespaceId,
                profile,
                token,
                max_depth=maxDepth,
                direction=direction,
                max_results=maxResults,
                relationship_filter=relationshipFilter,
                runtime_session_id=_cm_runtime_session_id(ctx, caller, namespaceId),
                request_id=correlation_id,
            ),
        )
        normalized = normalize_graph_traversal(result)
        if config.auth_enabled:
            result = _suppress_schema_unless_viewer(
                normalized, profile, namespaceId, _GRAPH_TRAVERSAL_SCHEMA_KEYS, "graph_traversal"
            )
        else:
            result = normalized
        duration_ms = int((time.perf_counter() - start) * 1000)
        if caller:
            log_tool_invocation(
                caller, "graph_traversal", namespaceId, duration_ms=duration_ms, correlation_id=correlation_id
            )
        return successful_result(result)

    except ClaimsExtractionError as e:
        if caller:
            log_tool_invocation(
                caller, "graph_traversal", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.info(
            "graph_traversal_rejected",
            namespace=namespaceId,
            boundary="authentication",
            error_type=type(e).__name__,
        )
        return semantic_error_result("AUTHENTICATION_REQUIRED", correlation_id=correlation_id)
    except GrantResolutionError as e:
        if caller:
            log_tool_invocation(
                caller, "graph_traversal", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.info(
            "graph_traversal_rejected",
            namespace=namespaceId,
            boundary="authorization",
            error_type=type(e).__name__,
        )
        return semantic_error_result(
            "SERVICE_UNAVAILABLE" if e.status_code >= 500 else "NAMESPACE_UNAVAILABLE",
            correlation_id=correlation_id,
        )
    except ContextManagerError as e:
        if caller:
            log_tool_invocation(
                caller, "graph_traversal", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.warning(
            "graph_traversal_cm_failed",
            namespace=namespaceId,
            boundary="context_manager",
            error_type=type(e).__name__,
            status=e.status_code,
        )
        if e.status_code == 400:
            return semantic_error_result("INVALID_REQUEST", correlation_id=correlation_id)
        if e.status_code == 401:
            return semantic_error_result("AUTHENTICATION_REQUIRED", correlation_id=correlation_id)
        return semantic_error_result(
            "NAMESPACE_UNAVAILABLE" if e.status_code in (403, 404) else "SERVICE_UNAVAILABLE",
            correlation_id=correlation_id,
        )
    except ResultNormalizationError as e:
        if caller:
            log_tool_invocation(
                caller, "graph_traversal", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.exception(
            "graph_traversal_result_invalid",
            namespace=namespaceId,
            boundary="result_normalization",
            error_type=type(e).__name__,
        )
        return semantic_error_result("INTERNAL_ERROR", correlation_id=correlation_id)
    except execution.RequestValidationError as e:
        if caller:
            log_tool_invocation(
                caller, "graph_traversal", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        logger.info(
            "graph_traversal_invalid",
            namespace=namespaceId,
            boundary="validation",
            error_type=type(e).__name__,
        )
        return semantic_error_result("INVALID_REQUEST", correlation_id=correlation_id)
    except Exception as e:
        logger.exception(
            "graph_traversal_failed",
            namespace=namespaceId,
            boundary="tool_handler",
            error_type=type(e).__name__,
        )
        if caller:
            log_tool_invocation(
                caller, "graph_traversal", namespaceId, success=False, error=str(e), correlation_id=correlation_id
            )
        return semantic_error_result("INTERNAL_ERROR", correlation_id=correlation_id)


# ── Metric Tools ──────────────────────────────────────────────────────

MetricCall = Callable[[LambdaClient, str, dict | None], Awaitable[dict[str, Any]]]


async def _metric_tool(ctx: Any, tool: str, namespace_id: str, call: MetricCall) -> CallToolResult:
    """Authorize ``tool`` (Cedar, as REST maps the operation), invoke the metric-service Lambda, audit the call.

    A 4xx/5xx from the metric service is raised as a tool error carrying its status and body, so an agent sees the
    same validation details a REST caller gets (e.g. which field ``metric.body-shape`` refused) and can correct the
    call.
    """
    start = time.perf_counter()
    caller: CallerIdentity | None = None

    def log_failure(error: str) -> None:
        if caller:
            log_tool_invocation(caller, tool, namespace_id, success=False, error=error)

    try:
        caller, profile = await _resolve_caller_and_profile(
            namespace_id,
            ctx,
            cedar_action=TOOL_CEDAR_ACTION[tool],
            cedar_resource_type=TOOL_CEDAR_RESOURCE_TYPE[tool],
            require_metric_identity=True,
        )
        token = _extract_bearer_token(ctx)
        authz_ctx = None
        if caller.user_id != "local-dev":
            authz_ctx = {**_build_authorizer_context(caller, profile), **_metric_schema_flags(profile)}
        result = await call(_get_lambda_client(), token, authz_ctx)
        log_tool_invocation(caller, tool, namespace_id, duration_ms=int((time.perf_counter() - start) * 1000))
        return successful_result(result)
    except (ClaimsExtractionError, GrantResolutionError) as e:
        log_failure(str(e))
        raise ValueError(str(e)) from e
    except LambdaApiError as e:
        log_failure(f"status {e.status_code}")
        if e.status_code >= 500:  # its body can carry internal error text: logged here, not handed to the agent
            logger.error(f"{tool}_metric_service_error", namespace=namespace_id, status=e.status_code, body=e.body)
            raise ValueError(f"metric-service {e.status_code}: internal error") from e
        raise ValueError(f"metric-service {e.status_code}: {e.body}") from e  # 4xx: the validation detail
    except LambdaInvokeError as e:
        logger.error(f"{tool}_metric_service_unavailable", namespace=namespace_id, error=str(e))
        log_failure("metric-service unavailable")
        raise ValueError("metric-service unavailable") from e
    except Exception as e:
        logger.error(f"{tool}_failed", namespace=namespace_id, error=str(e), exc_info=True)
        log_failure(str(e))
        raise


async def get_metric(ctx: Context, namespaceId: str, name: str, view: str | None = None) -> CallToolResult:
    """Get one metric definition by name.

    By default it reads a metric of any kind as ``model`` (``Metric``): its ``metricId``, ``kind`` (``raw``,
    ``fragment`` or ``aggregate``) and one body, ``sql``, ``sparql``, ``fragment`` or ``aggregate``. A raw SQL metric
    also answers ``metric``, its original shape: description, ``dataSourceId``, ``sourceTable``, ``aiContext`` and
    ``expression`` (per-dialect SQL). Use ``list_metrics`` to find names.

    Input keys match the Smithy ``GetMetric`` operation (``GET /namespaces/{namespaceId}/metrics/{name}``).

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        namespaceId: The namespace the metric belongs to.
        name: The metric's name.
        view: Leave out for both members. ``"models"`` answers ``model`` alone; ``"metrics"`` answers ``metric``
            alone and reads raw SQL metrics only, as COA v0.3.11. ``"model"`` is accepted as ``"models"``.

    Returns:
        JSON ``{model}``, with ``metric`` beside it for a raw SQL metric, matching the Smithy ``GetMetric`` output.
    """
    return await _metric_tool(
        ctx,
        "get_metric",
        namespaceId,
        lambda lc, token, authz: metric_tools.get_metric(
            lc, namespaceId, name, token, view=view, authorizer_context=authz
        ),
    )


def _definition(
    *,
    name: str | None,
    description: str,
    dataSourceId: str,
    sourceTable: str,
    expression: dict | None,
    fragment: dict | None,
    defaultTimeGrain: str | None,
    unit: str | None,
    returnType: str | None,
    aiContext: dict | None,
    ontologyConcepts: list[str] | None,
) -> dict[str, Any]:
    """The Smithy metric-definition body the create, update and validate operations share.

    ``name=None`` leaves the name out: an update names the metric in its path.
    """
    body: dict[str, Any] = {} if name is None else {"name": name}
    return body | {
        "description": description,
        "dataSourceId": dataSourceId,
        "sourceTable": sourceTable,
        "expression": expression,
        "fragment": fragment,
        "defaultTimeGrain": defaultTimeGrain,
        "unit": unit,
        "returnType": returnType,
        "aiContext": aiContext,
        "ontologyConcepts": ontologyConcepts,
    }


async def validate_metric(
    ctx: Context,
    namespaceId: str,
    name: str,
    description: str,
    dataSourceId: str,
    sourceTable: str,
    expression: dict | None = None,
    fragment: dict | None = None,
    defaultTimeGrain: str | None = None,
    unit: str | None = None,
    returnType: str | None = None,
    aiContext: dict | None = None,
    ontologyConcepts: list[str] | None = None,
) -> CallToolResult:
    """Validate a metric definition without saving it.

    Run this before ``create_metric`` or ``update_metric``: an ERROR finding predicts that the create or update is
    rejected, an INFO finding is advisory. Takes the same definition as ``create_metric``. Requires permission to
    manage metrics in the namespace.

    Input keys match the Smithy ``ValidateMetric`` operation (``POST /namespaces/{namespaceId}/metrics/validate``).

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        namespaceId: The namespace the metric would belong to.
        name: The metric's name.
        description: What the metric measures.
        dataSourceId: The approved data source the metric reads.
        sourceTable: The source table the metric reads.
        expression: Full-statement SQL, ``{"dialects": [{"dialect": "POSTGRESQL", "expression": "SELECT ..."}]}``.
            Send this or ``fragment``.
        fragment: Parameterized member body (Smithy ``FragmentSpec``); when sent it defines the metric.
        defaultTimeGrain: Default time grain (e.g. ``DAY``, ``MONTH``).
        unit: Unit of the value (e.g. ``USD``, ``count``).
        returnType: Data type of the value (e.g. ``decimal``).
        aiContext: Synonyms and guidance that help agents find the metric (Smithy ``MetricAiContext``).
        ontologyConcepts: Ontology concept URIs the metric is associated with.

    Returns:
        JSON ``{warnings}`` matching the Smithy ``ValidateMetric`` output.
    """
    definition = _definition(
        name=name,
        description=description,
        dataSourceId=dataSourceId,
        sourceTable=sourceTable,
        expression=expression,
        fragment=fragment,
        defaultTimeGrain=defaultTimeGrain,
        unit=unit,
        returnType=returnType,
        aiContext=aiContext,
        ontologyConcepts=ontologyConcepts,
    )
    return await _metric_tool(
        ctx,
        "validate_metric",
        namespaceId,
        lambda lc, token, authz: metric_tools.validate_metric(
            lc, namespaceId, definition, token, authorizer_context=authz
        ),
    )


async def create_metric(
    ctx: Context,
    namespaceId: str,
    name: str,
    description: str,
    dataSourceId: str,
    sourceTable: str,
    expression: dict | None = None,
    fragment: dict | None = None,
    defaultTimeGrain: str | None = None,
    unit: str | None = None,
    returnType: str | None = None,
    aiContext: dict | None = None,
    ontologyConcepts: list[str] | None = None,
    clientToken: str | None = None,
) -> CallToolResult:
    """Create a governed metric definition in the namespace.

    WRITES to the namespace: the metric becomes available to every caller who can read metrics. Call
    ``validate_metric`` first with the same definition and fix any ERROR finding. The data source must be approved
    and the source table must exist in it. Requires permission to manage metrics in the namespace; refused while
    the namespace is not ACTIVE.

    Input keys match the Smithy ``CreateMetric`` operation (``POST /namespaces/{namespaceId}/metrics``).

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        namespaceId: The namespace to create the metric in.
        name: The metric's name, unique in the namespace.
        description: What the metric measures.
        dataSourceId: The approved data source the metric reads.
        sourceTable: The source table the metric reads.
        expression: Full-statement SQL, ``{"dialects": [{"dialect": "POSTGRESQL", "expression": "SELECT ..."}]}``.
            Send this or ``fragment``.
        fragment: Parameterized member body (Smithy ``FragmentSpec``); when sent it defines the metric.
        defaultTimeGrain: Default time grain (e.g. ``DAY``, ``MONTH``).
        unit: Unit of the value (e.g. ``USD``, ``count``).
        returnType: Data type of the value (e.g. ``decimal``).
        aiContext: Synonyms and guidance that help agents find the metric (Smithy ``MetricAiContext``).
        ontologyConcepts: Ontology concept URIs the metric is associated with.
        clientToken: Optional idempotency token: a retry with the same token and definition within 24 hours returns
            the original result instead of creating a duplicate.

    Returns:
        JSON ``{metric, warnings}`` matching the Smithy ``CreateMetric`` output; for a ``fragment`` body,
        ``{model, warnings}``, the metric as ``get_metric`` reads it (``model``).
    """
    definition = _definition(
        name=name,
        description=description,
        dataSourceId=dataSourceId,
        sourceTable=sourceTable,
        expression=expression,
        fragment=fragment,
        defaultTimeGrain=defaultTimeGrain,
        unit=unit,
        returnType=returnType,
        aiContext=aiContext,
        ontologyConcepts=ontologyConcepts,
    ) | {"clientToken": clientToken}
    return await _metric_tool(
        ctx,
        "create_metric",
        namespaceId,
        lambda lc, token, authz: metric_tools.create_metric(
            lc, namespaceId, definition, token, authorizer_context=authz
        ),
    )


async def update_metric(
    ctx: Context,
    namespaceId: str,
    name: str,
    description: str,
    dataSourceId: str,
    sourceTable: str,
    expression: dict | None = None,
    fragment: dict | None = None,
    defaultTimeGrain: str | None = None,
    unit: str | None = None,
    returnType: str | None = None,
    aiContext: dict | None = None,
    ontologyConcepts: list[str] | None = None,
    convertToRawSql: bool = False,
) -> CallToolResult:
    """Replace an existing metric definition.

    WRITES to the namespace. This is a full replacement, not a patch: a member left out is cleared. Read the
    current definition with ``get_metric`` (its ``model``, or ``metric`` for raw SQL), change it, run
    ``validate_metric``, then send the whole definition. To keep a fragment metric, send its ``fragment``: an
    ``expression`` with no ``fragment`` over a fragment metric is refused (409 ``kind_mismatch``) unless
    ``convertToRawSql`` is true.
    Requires permission to manage metrics in the namespace; refused while the namespace is not ACTIVE.

    Input keys match the Smithy ``UpdateMetric`` operation (``PUT /namespaces/{namespaceId}/metrics/{name}``),
    except ``convertToRawSql``, which stands for its ``view=models`` query.

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        namespaceId: The namespace the metric belongs to.
        name: The name of the metric to replace.
        description: What the metric measures.
        dataSourceId: The approved data source the metric reads.
        sourceTable: The source table the metric reads.
        expression: Full-statement SQL, ``{"dialects": [{"dialect": "POSTGRESQL", "expression": "SELECT ..."}]}``.
            Send this or ``fragment``.
        fragment: Parameterized member body (Smithy ``FragmentSpec``); when sent it defines the metric.
        defaultTimeGrain: Default time grain (e.g. ``DAY``, ``MONTH``).
        unit: Unit of the value (e.g. ``USD``, ``count``).
        returnType: Data type of the value (e.g. ``decimal``).
        aiContext: Synonyms and guidance that help agents find the metric (Smithy ``MetricAiContext``).
        ontologyConcepts: Ontology concept URIs the metric is associated with.
        convertToRawSql: Set true only when the user explicitly asks to turn a fragment metric into a raw SQL
            metric: its fragment, parameters and presets are dropped (warning ``raw_sql_conversion``). Sends
            ``view=models``.

    Returns:
        JSON ``{metric, warnings}`` matching the Smithy ``UpdateMetric`` output; for a ``fragment`` body,
        ``{model, warnings}``, the metric as ``get_metric`` reads it (``model``).
    """
    definition = _definition(
        name=None,  # the name is the path's
        description=description,
        dataSourceId=dataSourceId,
        sourceTable=sourceTable,
        expression=expression,
        fragment=fragment,
        defaultTimeGrain=defaultTimeGrain,
        unit=unit,
        returnType=returnType,
        aiContext=aiContext,
        ontologyConcepts=ontologyConcepts,
    )
    return await _metric_tool(
        ctx,
        "update_metric",
        namespaceId,
        lambda lc, token, authz: metric_tools.update_metric(
            lc, namespaceId, name, definition, token, authorizer_context=authz, convert_to_raw_sql=convertToRawSql
        ),
    )


async def compile_metrics(
    ctx: Context,
    namespaceId: str,
    entity: str,
    metrics: list[str] | None = None,
    segments: list[dict] | None = None,
    read: Literal["count", "members"] | None = None,
    groupBy: list[dict] | None = None,
    filters: list[dict] | None = None,
    timeRange: dict | None = None,
    maxMembers: int | None = None,
    segmentLogic: Literal["AND", "OR"] | None = None,
    segmentGroups: list[dict] | None = None,
    expectedMetricRevisions: dict[str, int] | None = None,
    orderBy: list[str] | None = None,
    limit: int | None = None,
) -> CallToolResult:
    """Show the SQL or SPARQL a governed metric call would run, without running it.

    Takes one structured call over the namespace's governed metrics (the same call EvaluateMetrics answers) and
    returns the statement it compiles to: SQL on a SQL source (with its dialect and data source), SPARQL on a graph
    source. The call is authorized, validated, compiled and passed through the query firewall exactly as an
    evaluation, so the statement is the one an evaluation hands to its query engine, and a call an evaluation refuses
    before running anything is refused here with the same ``code``. Nothing is executed. Read-only.

    Input keys match the Smithy ``CompileMetrics`` operation
    (``POST /namespaces/{namespaceId}/evaluate-metrics/compile``).

    Args:
        ctx: MCP request context carrying the caller's identity and bearer token.
        namespaceId: The namespace whose governed catalog the call reads.
        entity: The governed entity whose members the call reads, by name.
        metrics: Metrics to compile, by name. Omit with ``read: "count"`` to count members.
        segments: Segments that select the members: ``[{"segment": "<name or id>", "params": {...}}]``; add
            ``"polarity": "exclude"`` to exclude a segment's members.
        read: ``count`` (a member count) or ``members`` (the members), instead of metrics.
        groupBy: Fields to group by: ``[{"field": "<dataset.field>", "grain": "MONTH"}]`` (grain optional).
        filters: Query-time filters on fields the metric declares filterable (Smithy ``EvaluateFilter``).
        timeRange: Time range over the metric's time dimension (Smithy ``EvaluateTimeRange``).
        maxMembers: For a ``members`` read: the most members it may return.
        segmentLogic: How the segments combine: ``AND`` (default) or ``OR``.
        segmentGroups: Bracketed segment groups (Smithy ``EvaluateSegmentGroup``).
        expectedMetricRevisions: Metric name to the revision you read; another current revision is refused
            ``revision_mismatch``.
        orderBy: Reserved: declared by Smithy, refused ``unsupported_feature`` until it is served.
        limit: Reserved: declared by Smithy, refused ``unsupported_feature`` until it is served.

    Returns:
        JSON matching the Smithy ``CompileMetrics`` output: ``{status: "ok", language: "SQL"|"SPARQL", query,
        dialect?, dataSourceId?, warnings?}`` or ``{status: "refused", code, message?}``.
    """
    call = {
        "entity": entity,
        "metrics": metrics,
        "segments": segments,
        "read": read,
        "groupBy": groupBy,
        "filters": filters,
        "timeRange": timeRange,
        "maxMembers": maxMembers,
        "segmentLogic": segmentLogic,
        "segmentGroups": segmentGroups,
        "expectedMetricRevisions": expectedMetricRevisions,
        "orderBy": orderBy,
        "limit": limit,
    }
    return await _metric_tool(
        ctx,
        "compile_metrics",
        namespaceId,
        lambda lc, token, authz: metric_tools.compile_metrics(lc, namespaceId, call, token, authorizer_context=authz),
    )


async def _model_tool(
    ctx: Context,
    tool: str,
    namespace_id: str,
    method: str,
    resource: str,
    *,
    path: dict[str, str] | None = None,
    query: dict | None = None,
    body: dict | None = None,
) -> CallToolResult:
    async def invoke(client: LambdaClient, token: str, authz: dict | None) -> dict:
        return await client.invoke_api(
            function_name=metric_tools.function_name(),
            method=method,
            resource=resource,
            path_params={"namespaceId": namespace_id, **(path or {})},
            query_params=query,
            body=body,
            bearer_token=token,
            authorizer_context=authz,
            discard_success_body=method == "DELETE",
        )

    return await _metric_tool(ctx, tool, namespace_id, invoke)


async def get_metric_catalog(ctx: Context, namespaceId: str) -> CallToolResult:
    """List the SQL and Graph model entities, segments and metrics the caller may read.

    Returns GetEvaluateCatalog. Source and ontology details follow their independent schema rights.
    """
    return await _model_tool(ctx, "get_metric_catalog", namespaceId, "GET", EVALUATE_CATALOG_RESOURCE)


async def evaluate_metrics(
    ctx: Context,
    namespaceId: str,
    entity: str,
    metrics: list[str] | None = None,
    segments: list[dict] | None = None,
    read: Literal["count", "members"] | None = None,
    groupBy: list[dict] | None = None,
    filters: list[dict] | None = None,
    timeRange: dict | None = None,
    maxMembers: int | None = None,
    segmentLogic: Literal["AND", "OR"] | None = None,
    segmentGroups: list[dict] | None = None,
    expectedMetricRevisions: dict[str, int] | None = None,
    timeoutMs: int | None = None,
    orderBy: list[str] | None = None,
    limit: int | None = None,
) -> CallToolResult:
    """Answer a structured SQL or Graph metric call under the caller's current grants.

    Read count or members, or name metrics. Segment filters, grouping, time ranges and revision guards are
    interpreted exactly as on REST. A direct MCP evaluation has the metric function's budget (140 seconds by
    default), bounded by the Lambda's remaining time. REST uses the configured integration timeout (29 seconds
    by default). timeoutMs can shorten either budget. When the engine cannot answer a definition, it returns a
    typed refusal.
    """
    call = {
        "entity": entity,
        "metrics": metrics,
        "segments": segments,
        "read": read,
        "groupBy": groupBy,
        "filters": filters,
        "timeRange": timeRange,
        "maxMembers": maxMembers,
        "segmentLogic": segmentLogic,
        "segmentGroups": segmentGroups,
        "expectedMetricRevisions": expectedMetricRevisions,
        "timeoutMs": timeoutMs,
        "orderBy": orderBy,
        "limit": limit,
    }
    return await _model_tool(
        ctx, "evaluate_metrics", namespaceId, "POST", EVALUATE_METRICS_RESOURCE, body=metric_tools.present(call)
    )


def _model_import_body(source: str, documents: list[dict], loss: list[dict] | None, replace: bool | None) -> dict:
    return metric_tools.present(
        {
            "documentFormat": "governed-documents",
            "dataSourceId": source,
            "documents": documents,
            "loss": loss,
            "replace": replace,
        }
    )


async def validate_metric_model(
    ctx: Context,
    namespaceId: str,
    dataSourceId: str,
    documents: list[dict],
    loss: list[dict] | None = None,
    replace: bool | None = None,
) -> CallToolResult:
    """Validate inline SQL or Graph model documents without writing or publishing.

    Each document is {kind, key, document}: a dataset, relationship, entity, segment or metric. Use the registered
    source's identifiers and describe_schema for its schema. This calls ImportMetrics with dryRun=true and uses
    the same grant and definition checks as import_metric_model.
    """
    body = _model_import_body(dataSourceId, documents, loss, replace)
    body["dryRun"] = True
    return await _model_tool(ctx, "validate_metric_model", namespaceId, "POST", IMPORT_METRICS_RESOURCE, body=body)


async def import_metric_model(
    ctx: Context,
    namespaceId: str,
    dataSourceId: str,
    documents: list[dict],
    loss: list[dict] | None = None,
    replace: bool | None = None,
) -> CallToolResult:
    """Import inline SQL or Graph model documents atomically; validate with validate_metric_model first.

    Each document is {kind, key, document}. Graph models use a graphClass dataset, RDF_IRI entity, SPARQL segment
    and an aggregate metric over declared fields. Use identifiers from describe_schema; do not invent predicates.
    The source must be registered and approved. Existing grants determine which definitions can be written, and
    reference and declaration checks still apply. replace=true replaces visible keys; it grants no extra access.
    """
    body = _model_import_body(dataSourceId, documents, loss, replace)
    return await _model_tool(ctx, "import_metric_model", namespaceId, "POST", IMPORT_METRICS_RESOURCE, body=body)


async def list_segments(
    ctx: Context, namespaceId: str, maxResults: int | None = None, nextToken: str | None = None
) -> CallToolResult:
    """List the caller's readable SQL and Graph segments, with optional paging."""
    query = metric_tools.present(
        {"maxResults": str(maxResults) if maxResults is not None else None, "nextToken": nextToken}
    )
    return await _model_tool(ctx, "list_segments", namespaceId, "GET", LIST_SEGMENTS_RESOURCE, query=query or None)


_SEGMENT_ID = re.compile(r"[A-Za-z0-9_]+")


def _segment_id(value: str) -> None:
    """Validate the stored segment key without echoing the supplied value."""
    if not isinstance(value, str) or not _SEGMENT_ID.fullmatch(value):
        raise ValueError("segmentId must contain only letters, digits or underscores")


async def get_segment(ctx: Context, namespaceId: str, segmentId: str) -> CallToolResult:
    """Read a SQL or Graph segment by its stable id, subject to grants and schema rights."""
    _segment_id(segmentId)
    return await _model_tool(ctx, "get_segment", namespaceId, "GET", SEGMENT_RESOURCE, path={"segmentId": segmentId})


async def delete_segment(ctx: Context, namespaceId: str, segmentId: str) -> DeleteMetricResourceToolResult:
    """Delete a segment by id with manageMetric permission on an active namespace.

    The service refuses a referenced segment or a definition outside the caller's current grant.
    """
    _segment_id(segmentId)
    if len(segmentId) > 128:
        raise ValueError("segmentId must be at most 128 characters")
    return await _model_tool(
        ctx, "delete_segment", namespaceId, "DELETE", SEGMENT_RESOURCE, path={"segmentId": segmentId}
    )


async def delete_metric(
    ctx: Context, namespaceId: str, name: str, view: str | None = None
) -> DeleteMetricResourceToolResult:
    """Delete a metric of any kind (raw SQL, SPARQL, fragment or aggregate) by name, with manageMetric permission.

    DeleteMetric keeps its grant checks, its reference checks (``in_use``) and both store projections. Leave ``view``
    out (or pass ``"models"``) to delete any kind; ``"metrics"`` deletes raw SQL metrics only, as COA v0.3.11. Read the
    name with get_metric or get_metric_catalog before deleting.
    """
    return await _model_tool(
        ctx,
        "delete_metric",
        namespaceId,
        "DELETE",
        METRIC_RESOURCE,
        path={"name": name},
        query={"view": view} if view is not None else None,
    )


# The metric tools that only read or check: always registered.
METRIC_READ_TOOLS = (
    get_metric,
    validate_metric,
    compile_metrics,
    get_metric_catalog,
    evaluate_metrics,
    validate_metric_model,
    list_segments,
    get_segment,
)

# The metric tools that write or delete: registered only with the deploy-time opt-in (metric_write_tools_on).
METRIC_WRITE_TOOLS = (
    create_metric,
    update_metric,
    import_metric_model,
    delete_segment,
    delete_metric,
)


def register_metric_tools(app: FastMCP, *, writes: bool) -> None:
    """Register the metric tools, which invoke the metric Lambda directly.

    The read tools always; the write tools only with ``writes``, so a client that auto-approves the whole server
    cannot change or delete a metric on a deployment that did not opt in.
    """
    for tool in (*METRIC_READ_TOOLS, *(METRIC_WRITE_TOOLS if writes else ())):
        app.add_tool(tool)


register_metric_tools(mcp, writes=metric_write_tools_on())


def registered_tools(app: FastMCP) -> list[str]:
    """The names of the tools ``app`` serves, sorted."""
    return sorted(tool.name for tool in asyncio.run(app.list_tools()))


# ── Entrypoint ────────────────────────────────────────────────────────

if __name__ == "__main__":
    from coa_common.logging import setup_logging

    setup_logging(config.log_level)
    logger.info(
        "mcp_server_starting",
        host=config.mcp_host,
        port=config.mcp_port,
        auth_enabled=config.auth_enabled,
        tools=registered_tools(mcp),
    )

    if os.environ.get("SCL_ALLOW_CORS", "false").lower() == "true":
        from .dev_support import add_cors_middleware

        starlette_app = mcp.streamable_http_app()
        add_cors_middleware(starlette_app)
        import uvicorn

        uvicorn.run(starlette_app, host=config.mcp_host, port=config.mcp_port)
    else:
        mcp.run(transport="streamable-http")
