# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for MCPConfig environment-variable loading.

MCPConfig is a pydantic BaseSettings that reads SCL_-prefixed env vars.
These tests verify defaults and that env vars override them.
"""

from __future__ import annotations

import re

import pytest
from coa_mcp.config import MCPConfig


@pytest.mark.unit
class TestMCPConfig:
    def test_defaults_when_no_env(self, monkeypatch):
        for var in (
            "SCL_ENVIRONMENT",
            "SCL_LOG_LEVEL",
            "SCL_AWS_REGION",
            "SCL_MCP_HOST",
            "SCL_MCP_PORT",
            "SCL_AUTH_ENABLED",
            # aws_region falls back to these, so clear them too.
            "AWS_REGION",
            "AWS_DEFAULT_REGION",
        ):
            monkeypatch.delenv(var, raising=False)
        config = MCPConfig()
        assert config.environment == "dev"
        assert config.log_level == "INFO"
        assert config.aws_region == "us-east-1"
        assert config.mcp_host == "127.0.0.1"
        assert config.mcp_port == 8000
        assert config.auth_enabled is True

    def test_aws_region_env_override(self, monkeypatch):
        monkeypatch.setenv("SCL_AWS_REGION", "eu-central-1")
        assert MCPConfig().aws_region == "eu-central-1"

    def test_listener_defaults_to_loopback(self, monkeypatch):
        monkeypatch.delenv("SCL_MCP_HOST", raising=False)
        assert MCPConfig().mcp_host == "127.0.0.1"

    def test_explicit_host_override_still_allows_the_deployed_listener(self, monkeypatch):
        monkeypatch.setenv("SCL_MCP_HOST", "0.0.0.0")
        assert MCPConfig().mcp_host == "0.0.0.0"

    def test_aws_region_follows_runtime_environment(self, monkeypatch):
        # The MCP stack sets AWS_REGION (not SCL_AWS_REGION), so the config
        # must resolve the deploy region from the runtime environment.
        monkeypatch.delenv("SCL_AWS_REGION", raising=False)
        monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
        monkeypatch.setenv("AWS_REGION", "us-west-2")
        assert MCPConfig().aws_region == "us-west-2"

    def test_aws_region_falls_back_to_aws_default_region(self, monkeypatch):
        monkeypatch.delenv("SCL_AWS_REGION", raising=False)
        monkeypatch.delenv("AWS_REGION", raising=False)
        monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-1")
        assert MCPConfig().aws_region == "ap-northeast-1"

    def test_scl_aws_region_takes_precedence_over_runtime(self, monkeypatch):
        # The SCL_ prefixed var stays an explicit operator override.
        monkeypatch.setenv("SCL_AWS_REGION", "eu-west-1")
        monkeypatch.setenv("AWS_REGION", "us-west-2")
        assert MCPConfig().aws_region == "eu-west-1"

    def test_auth_enabled_env_override(self, monkeypatch):
        monkeypatch.delenv("SCL_MCP_MODE", raising=False)
        monkeypatch.setenv("SCL_AUTH_ENABLED", "false")
        assert MCPConfig().auth_enabled is False

    def test_mcp_port_env_override_coerced_to_int(self, monkeypatch):
        monkeypatch.setenv("SCL_MCP_PORT", "9001")
        config = MCPConfig()
        assert config.mcp_port == 9001
        assert isinstance(config.mcp_port, int)


@pytest.mark.unit
class TestAuthDisabledGuard:
    """SCL_AUTH_ENABLED=false is a local-dev switch: it must never take effect in the container."""

    @pytest.mark.parametrize("disabled", ["false", "0", "off", "FALSE"])
    def test_auth_disabled_in_mcp_container_refuses_to_start(self, monkeypatch, disabled):
        monkeypatch.setenv("SCL_MCP_MODE", "true")
        monkeypatch.setenv("SCL_AUTH_ENABLED", disabled)
        with pytest.raises(ValueError, match="SCL_AUTH_ENABLED=false"):
            MCPConfig()

    def test_auth_enabled_in_mcp_container_is_accepted(self, monkeypatch):
        monkeypatch.setenv("SCL_MCP_MODE", "true")
        monkeypatch.delenv("SCL_AUTH_ENABLED", raising=False)
        assert MCPConfig().auth_enabled is True

    @pytest.mark.parametrize("mcp_mode", [None, "false", ""])
    def test_auth_disabled_outside_container_still_allowed(self, monkeypatch, mcp_mode):
        monkeypatch.delenv("SCL_MCP_HOST", raising=False)
        if mcp_mode is None:
            monkeypatch.delenv("SCL_MCP_MODE", raising=False)
        else:
            monkeypatch.setenv("SCL_MCP_MODE", mcp_mode)
        monkeypatch.setenv("SCL_AUTH_ENABLED", "false")
        assert MCPConfig().auth_enabled is False

    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "devbox.example.com"])
    def test_auth_disabled_on_a_network_listener_refuses_to_start(self, monkeypatch, host):
        monkeypatch.delenv("SCL_MCP_MODE", raising=False)
        monkeypatch.setenv("SCL_AUTH_ENABLED", "false")
        monkeypatch.setenv("SCL_MCP_HOST", host)
        with pytest.raises(ValueError, match="SCL_MCP_HOST"):
            MCPConfig()

    @pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
    def test_auth_disabled_on_loopback_is_allowed(self, monkeypatch, host):
        monkeypatch.delenv("SCL_MCP_MODE", raising=False)
        monkeypatch.setenv("SCL_AUTH_ENABLED", "false")
        monkeypatch.setenv("SCL_MCP_HOST", host)
        assert MCPConfig().mcp_host == host

    # FastMCP checks Host and Origin only for the three hosts above, so other loopback addresses and spellings are
    # refused: without authentication, the server would run without those checks.
    @pytest.mark.parametrize("host", ["127.0.0.2", "127.255.255.254", "0:0:0:0:0:0:0:1", "LOCALHOST"])
    def test_auth_disabled_on_another_loopback_address_refuses_to_start(self, monkeypatch, host):
        monkeypatch.delenv("SCL_MCP_MODE", raising=False)
        monkeypatch.setenv("SCL_AUTH_ENABLED", "false")
        monkeypatch.setenv("SCL_MCP_HOST", host)
        with pytest.raises(ValueError, match=re.escape("SCL_MCP_HOST must be 127.0.0.1, localhost or ::1")):
            MCPConfig()


_LOOPBACK_ALLOWED_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
_LOOPBACK_ALLOWED_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]


@pytest.mark.unit
class TestTransportSecurity:
    """The Host and Origin checks (DNS-rebinding protection) server.py passes to FastMCP."""

    @pytest.mark.parametrize("auth", ["true", "false"])
    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
    def test_a_loopback_bind_checks_host_and_origin(self, monkeypatch, host, auth):
        monkeypatch.delenv("SCL_MCP_MODE", raising=False)
        monkeypatch.setenv("SCL_AUTH_ENABLED", auth)
        monkeypatch.setenv("SCL_MCP_HOST", host)
        settings = MCPConfig().transport_security()
        assert settings.enable_dns_rebinding_protection is True
        assert settings.allowed_hosts == _LOOPBACK_ALLOWED_HOSTS
        assert settings.allowed_origins == _LOOPBACK_ALLOWED_ORIGINS

    @pytest.mark.parametrize("host", ["0.0.0.0", "127.0.0.2"])
    def test_any_other_bind_needs_authentication_and_keeps_the_checks_off(self, monkeypatch, host):
        # The deployed container binds 0.0.0.0 behind AgentCore's ingress and authorizer, with the checks off as before.
        monkeypatch.delenv("SCL_MCP_MODE", raising=False)
        monkeypatch.delenv("SCL_AUTH_ENABLED", raising=False)
        monkeypatch.setenv("SCL_MCP_HOST", host)
        config = MCPConfig()
        assert config.auth_enabled is True
        assert config.transport_security().enable_dns_rebinding_protection is False
