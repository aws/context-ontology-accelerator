# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The serve value index keeps a failed column read only for the short TTL."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import coa_serve.tier1.value_index as vi
import pytest
from coa_serve.main import _build_value_index
from coa_serve.tier2.sql_firewall import FirewallResult, SQLFirewall

from tests.unit.test_value_index import _DEFS

pytestmark = pytest.mark.unit


def _allowing_firewall() -> MagicMock:
    firewall = MagicMock()
    firewall.evaluate.side_effect = lambda sql, *_a, **_k: FirewallResult(denied=False, authorized_sql=sql)
    return firewall


async def _expiry(index: vi.SqlValueIndex, profile: dict) -> float:
    await index.resolver_for("ns", _DEFS, profile)
    ((expires, _resolver),) = index._cache.values()
    return expires


@pytest.mark.asyncio
async def test_a_failed_read_is_cached_for_the_partial_ttl_only(monkeypatch) -> None:
    monkeypatch.setattr(vi.time, "monotonic", lambda: 1000.0)
    executor = AsyncMock()
    executor.execute.side_effect = RuntimeError("ThrottlingException")
    index = _build_value_index(_allowing_firewall(), executor)

    assert await _expiry(index, {}) == 1030.0
    assert executor.execute.await_count > 0


@pytest.mark.asyncio
async def test_a_denied_read_is_cached_for_the_partial_ttl_only(monkeypatch) -> None:
    monkeypatch.setattr(vi.time, "monotonic", lambda: 1000.0)
    index = _build_value_index(SQLFirewall(), AsyncMock())

    assert await _expiry(index, {"userId": "u", "globalRoles": ["admin"]}) == 1030.0


@pytest.mark.asyncio
async def test_a_successful_empty_read_keeps_the_full_ttl(monkeypatch) -> None:
    monkeypatch.setattr(vi.time, "monotonic", lambda: 1000.0)
    executor = AsyncMock()
    executor.execute.return_value = MagicMock(
        rows=[], columns=[], row_count=0, truncated=False, engine="athena", column_types={}
    )
    index = _build_value_index(_allowing_firewall(), executor)

    assert await _expiry(index, {}) == 1300.0
