# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Audit logging for MCP tool invocations.

Logs agent identity for audit trail. The agent identity is logged for audit
but does not drive authorization decisions.
"""

from __future__ import annotations

from typing import Any

import structlog

from .auth.claims import CallerIdentity

logger = structlog.get_logger(__name__)


def log_tool_invocation(
    caller: CallerIdentity,
    tool_name: str,
    namespace_id: str | None,
    *,
    success: bool = True,
    error: str | None = None,
    duration_ms: int | None = None,
    correlation_id: str | None = None,
    include_debug_info: bool | None = None,
    include_agent_identity: bool = True,
    asserted_agent_id: str | None = None,
) -> None:
    """Log an MCP tool invocation for audit purposes.

    Agent identity is logged but NOT used for authorization decisions.
    Authorization is based on the delegating USER identity (caller.user_id).
    ``include_debug_info`` records a ``query`` request for the generated SQL and
    SPARQL; it is omitted from the line when ``None`` (other tools).
    """
    log_fn = logger.info if success else logger.warning
    extra: dict[str, Any] = {} if include_debug_info is None else {"include_debug_info": include_debug_info}
    if asserted_agent_id is not None:
        extra["asserted_agent_id"] = asserted_agent_id
    log_fn(
        "mcp_tool_invocation",
        tool=tool_name,
        namespace=namespace_id,
        user_id=caller.user_id,
        agent_id=caller.agent_id if include_agent_identity else None,
        success=success,
        error=error,
        duration_ms=duration_ms,
        correlation_id=correlation_id,
        **extra,
    )
