# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Configuration for the workflow-agents MCP server, read from the environment.

The server's own settings use the ``SCL_`` prefix. The identity and platform settings
(``JWT_ISSUER_URL``, ``JWT_CLIENT_ID``, ``GROUP_CLAIM_NAME``, ``AWS_REGION``, ``LOG_LEVEL``)
use their bare names, as the other COA services do.
"""

from __future__ import annotations

import re
from typing import Literal

from coa_common.config import resolve_region
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

# Where the review files are written (``SCL_REVIEW_DIR``), relative to the working directory unless absolute.
DEFAULT_REVIEW_DIR = "coa-reviews"

_LOOPBACK_NETLOCS = ("127.0.0.1", "localhost", "[::1]")
# Host headers the server always accepts (FastMCP's ``host:*`` means any port).
LOOPBACK_HOSTS = tuple(f"{host}:*" for host in _LOOPBACK_NETLOCS)
# Origin headers the server accepts: loopback pages, which include every allowed CORS origin.
LOOPBACK_ORIGINS = tuple(f"http://{host}:*" for host in _LOOPBACK_NETLOCS)
# A Host header value: dot-separated name labels or an IPv6 literal, then ``:port`` (1-65535, checked
# in the validator) or ``:*``, or neither.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOST_ENTRY = re.compile(rf"(?P<name>{_LABEL}(?:\.{_LABEL})*|\[[0-9A-Fa-f:.]+\])(?::(?P<port>[1-9][0-9]{{0,4}}|\*))?")


def _is_loopback_origin(origin: str) -> bool:
    """True for exactly ``http://{127.0.0.1|localhost|[::1]}:<port>``, port 1-65535 and not 80."""
    scheme, _, rest = origin.partition("://")
    host, _, port = rest.rpartition(":")
    return (
        scheme == "http"
        and host in _LOOPBACK_NETLOCS
        and port.isascii()
        and port.isdigit()
        and not port.startswith("0")
        and 1 <= int(port) <= 65535
        and port != "80"
    )


class WorkflowAgentsConfig(BaseSettings):
    """Runtime configuration for the workflow-agents server."""

    model_config = {"env_prefix": "SCL_", "populate_by_name": True}

    # ── COA ──────────────────────────────────────────────────────────
    # Base URL of the COA Control Plane REST API.
    api_endpoint: str = ""

    # ── Inbound identity ─────────────────────────────────────────────
    # The IdP issuer every caller token must carry.
    jwt_issuer_url: str = Field(default="", validation_alias="JWT_ISSUER_URL")
    # The COA web app client id (SSM /<prefix>/userpool-client-id): the only accepted
    # inbound audience, because the REST API accepts only that client's tokens.
    jwt_client_id: str = Field(default="", validation_alias="JWT_CLIENT_ID")
    # Group claim for non-Cognito IdPs (Cognito always uses cognito:groups).
    group_claim_name: str = Field(default="groups", validation_alias="GROUP_CLAIM_NAME")

    # ── AWS ──────────────────────────────────────────────────────────
    aws_region: str = Field(default_factory=resolve_region, validation_alias="AWS_REGION")

    # ── MCP server ───────────────────────────────────────────────────
    # Loopback by default. The container sets 0.0.0.0, so the published port is the
    # boundary there: publish it to 127.0.0.1 only (see the Dockerfile).
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8000
    # Comma-separated loopback browser origins allowed to call the server cross-origin
    # (a local browser MCP client). Empty -> no CORS middleware. Anything else is refused.
    allow_cors_origins: str = ""
    # Comma-separated extra Host header values to accept (``name``, ``name:port`` or
    # ``name:*``), for a server reached under your own hostname. Loopback is always
    # accepted. FastMCP refuses any other Host or Origin (DNS-rebinding protection).
    mcp_allowed_hosts: str = ""
    # Case-insensitive; WARN and FATAL mean WARNING and CRITICAL.
    log_level: LogLevel = Field(default="INFO", validation_alias="LOG_LEVEL")

    # ── Review files ─────────────────────────────────────────────────
    # The directory the review tools write to and read from, created on first use with mode 0700. The tools
    # never take a path, so nothing outside it is touched.
    review_dir: str = DEFAULT_REVIEW_DIR

    # ── Run limits ───────────────────────────────────────────────────
    # The run's deadline for polls; the call's backstop fires BACKSTOP_GRACE_S later (server.py).
    run_deadline_s: float = 3300.0

    # ── Bedrock ──────────────────────────────────────────────────────
    # Empty -> the Strands/SDK provider default model.
    bedrock_model_id: str = ""
    # Unset -> not sent: newer models (e.g. claude-sonnet-5) reject
    # `temperature` with a ValidationException instead of ignoring it.
    bedrock_temperature: float | None = None
    # An optional Bedrock guardrail of your own; empty -> none.
    guardrail_id: str = ""
    guardrail_version: str = ""

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalise_log_level(cls, value: object) -> object:
        """Upper-case the level and map the stdlib's WARN/FATAL spellings."""
        if not isinstance(value, str):
            return value
        level = value.strip().upper()
        return {"WARN": "WARNING", "FATAL": "CRITICAL"}.get(level, level)

    @field_validator("allow_cors_origins")
    @classmethod
    def _check_cors_origins(cls, value: str) -> str:
        """Refuse anything but exact loopback ``http://host:port`` origins, at startup.

        Only these pass FastMCP's DNS-rebinding protection on a loopback bind, and this
        exact form is what a browser sends as ``Origin``.
        """
        origins = [o.strip() for o in value.split(",") if o.strip()]
        for origin in origins:
            if "*" in origin:
                raise ValueError("SCL_ALLOW_CORS_ORIGINS must list exact origins; '*' is refused")
            if not _is_loopback_origin(origin):
                raise ValueError(
                    f"SCL_ALLOW_CORS_ORIGINS entry {origin!r} is not a loopback origin "
                    f"(http://127.0.0.1:<port>, http://localhost:<port> or http://[::1]:<port>)"
                )
        return ",".join(origins)

    @field_validator("mcp_allowed_hosts")
    @classmethod
    def _check_allowed_hosts(cls, value: str) -> str:
        """Refuse anything but host names or literals, with an optional port or ``:*``, at startup."""
        hosts = [h.strip() for h in value.split(",") if h.strip()]
        for host in hosts:
            match = _HOST_ENTRY.fullmatch(host)
            port = match.group("port") if match else None
            if not match or len(match.group("name")) > 253 or (port and port != "*" and int(port) > 65535):
                raise ValueError(
                    f"SCL_MCP_ALLOWED_HOSTS entry {host!r} is not a host "
                    "(name, name:port or name:*, port 1-65535; '*' is refused)"
                )
        # Lower-cased after the check, so the check sees the entry as typed: FastMCP compares the
        # Host header exactly, and clients normally send it in lower case.
        return ",".join(hosts).lower()

    @property
    def cors_origins(self) -> tuple[str, ...]:
        """The configured CORS origins; empty when CORS is off."""
        return tuple(self.allow_cors_origins.split(",")) if self.allow_cors_origins else ()

    @property
    def allowed_hosts(self) -> tuple[str, ...]:
        """Host headers FastMCP accepts: loopback, then ``SCL_MCP_ALLOWED_HOSTS``."""
        extra = tuple(self.mcp_allowed_hosts.split(",")) if self.mcp_allowed_hosts else ()
        return (*LOOPBACK_HOSTS, *extra)

    def missing_required(self) -> list[str]:
        """Names of the unset settings needed to verify callers or call COA.

        An empty ``JWT_CLIENT_ID`` would turn off the audience check, so it is required.
        """
        return [
            name
            for name, value in (
                ("SCL_API_ENDPOINT", self.api_endpoint),
                ("JWT_ISSUER_URL", self.jwt_issuer_url),
                ("JWT_CLIENT_ID", self.jwt_client_id),
            )
            if not value
        ]

    def validate_required(self) -> None:
        """Raise if a required setting is unset. The entrypoint checks at startup; importing needs none."""
        missing = self.missing_required()
        if missing:
            raise RuntimeError(f"Missing required environment variable(s): {', '.join(missing)}")
