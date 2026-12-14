# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve's internal call timeouts are environment settings, with defaults that cover a cold start."""

from __future__ import annotations

import importlib

import pytest
from coa_serve import timeouts

pytestmark = pytest.mark.unit


class TestEnvSeconds:
    def test_unset_uses_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("X_TIMEOUT_S", raising=False)
        assert timeouts.env_seconds("X_TIMEOUT_S", 20.0) == 20.0

    def test_a_valid_value_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("X_TIMEOUT_S", "45.5")
        assert timeouts.env_seconds("X_TIMEOUT_S", 20.0) == 45.5

    @pytest.mark.parametrize("raw", ["abc", "0", "-3", "nan", "inf"])
    def test_an_invalid_value_falls_back(self, monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
        monkeypatch.setenv("X_TIMEOUT_S", raw)
        assert timeouts.env_seconds("X_TIMEOUT_S", 20.0) == 20.0


class TestSettings:
    def test_the_defaults_cover_a_cold_start(self) -> None:
        assert timeouts.GOVERNED_CATALOG_TIMEOUT_S >= 15 and timeouts.GRAPH_VALUE_TIMEOUT_S >= 15

    def test_the_catalog_timeout_is_read_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SERVE_GOVERNED_CATALOG_TIMEOUT_S", "42")
        try:
            assert importlib.reload(timeouts).GOVERNED_CATALOG_TIMEOUT_S == 42.0
        finally:
            monkeypatch.delenv("SERVE_GOVERNED_CATALOG_TIMEOUT_S")
            importlib.reload(timeouts)

    def test_the_neptune_default_is_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_serve.clients import neptune

        monkeypatch.delenv("NEPTUNE_TIMEOUT", raising=False)
        assert neptune.read_timeout_s() == 30.0 and neptune.server_timeout_ms() == 29_000


class TestFailedCatalogReadIsRemembered:
    async def test_a_failed_catalog_read_is_not_waited_out_again(self) -> None:
        from unittest.mock import AsyncMock

        from coa_serve.tier1.governed_route import GovernedCatalogReader

        client = AsyncMock()
        client.catalog.side_effect = TimeoutError
        reader = GovernedCatalogReader(client)
        assert await reader.views("ns", "token", None) == ()
        assert await reader.views("ns", "token", None) == ()
        assert client.catalog.await_count == 1
