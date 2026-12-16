# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MCP Server configuration."""

from __future__ import annotations

import os
from typing import Literal

from coa_common.config import resolve_region
from coa_common.flags import flag_on
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings

# Set to "true" on the MCP runtime only with CDK context or Terraform variable ``mcp_metric_write_tools=true``.
METRIC_WRITE_TOOLS_ENV = "MCP_METRIC_WRITE_TOOLS_ENABLED"

# The SCL_MCP_HOST values that count as loopback: exactly the hosts FastMCP itself checks Host and Origin for, so a
# server running with SCL_AUTH_ENABLED=false always has those checks. Other loopback addresses (127.0.0.2) do not count.
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def metric_write_tools_on() -> bool:
    """Whether the deployment registers the metric tools that write or delete (``MCP_METRIC_WRITE_TOOLS_ENABLED``).

    Off by default: a deployment serves the read tools only, as the v0.3.11 MCP server did, so an MCP client that
    auto-approves every COA tool cannot write or delete a metric until the operator opts in.
    """
    return flag_on(METRIC_WRITE_TOOLS_ENV, default=False)


class MCPConfig(BaseSettings):
    """Configuration for the MCP Server.

    Values are loaded from environment variables with the ``SCL_`` prefix.
    """

    model_config = {"env_prefix": "SCL_"}

    # General
    environment: str = "dev"
    log_level: str = "INFO"

    # AWS — SCL_AWS_REGION wins when set; otherwise resolve from the runtime
    # environment (AWS_REGION, then AWS_DEFAULT_REGION, then us-east-1).
    # Nothing in infra/ sets SCL_AWS_REGION — the MCP stack sets AWS_REGION —
    # so a hardcoded default here pinned every deployment's downstream calls
    # (Lambda invokes, Context Manager endpoint) to us-east-1 and broke every
    # MCP tool in any other region. default_factory keeps the pydantic
    # env lookup precedence intact while making the fallback region-aware.
    aws_region: str = Field(default_factory=resolve_region)

    # MCP Server. Loopback by default, so a local run (often with SCL_AUTH_ENABLED=false) is not reachable from
    # other machines; the AgentCore container sets SCL_MCP_HOST=0.0.0.0 (mcp-stack.ts), where the runtime's VPC
    # networking and JWT authorizer are the boundary.
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8000

    # How tool calls map onto Context Manager runtime sessions (microVMs):
    # "mcp_session" (default) = one per (caller, MCP session); "caller" = one per
    # (caller, namespace), for clients that open a new MCP session per tool call.
    cm_session_scope: Literal["mcp_session", "caller"] = "mcp_session"

    # Auth
    auth_enabled: bool = True

    @model_validator(mode="after")
    def _refuse_auth_disabled_in_container(self) -> MCPConfig:
        # SCL_MCP_MODE=true is what makes the shared container image start the MCP
        # server (packages/context-manager/Dockerfile), so it marks every deployed run.
        if not self.auth_enabled and os.environ.get("SCL_MCP_MODE") == "true":
            raise ValueError(
                "SCL_AUTH_ENABLED=false is for local development only and cannot be used "
                "with SCL_MCP_MODE=true (the deployed MCP runtime)."
            )
        if not self.auth_enabled and self.mcp_host not in _LOOPBACK_HOSTS:
            raise ValueError(
                f"SCL_AUTH_ENABLED=false runs tools without authentication, so SCL_MCP_HOST must be "
                f"127.0.0.1, localhost or ::1, not {self.mcp_host!r}."
            )
        return self

    def transport_security(self) -> TransportSecuritySettings:
        """FastMCP's Host and Origin checks (DNS-rebinding protection): on for the three loopback hosts, off otherwise.

        Passed to FastMCP explicitly, so the checks do not rest on FastMCP's own default. Any other bind runs with
        authentication, because the validator refuses SCL_AUTH_ENABLED=false there; the deployed container binds
        0.0.0.0 behind AgentCore's ingress and authorizer, as before.
        """
        if self.mcp_host not in _LOOPBACK_HOSTS:
            return TransportSecuritySettings(enable_dns_rebinding_protection=False)
        netlocs = [f"[{host}]" if ":" in host else host for host in _LOOPBACK_HOSTS]
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"{netloc}:*" for netloc in netlocs],
            allowed_origins=[f"http://{netloc}:*" for netloc in netlocs],
        )
