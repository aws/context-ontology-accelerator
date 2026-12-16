# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve's value-index reader honours the RunSql contract: a failed read is None, not an empty column."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from coa_serve.sql_execution import SqlExecutionStatus

pytestmark = pytest.mark.unit

main = pytest.importorskip("coa_serve.main")


class _StubService:
    """SqlExecutionService stand-in returning a fixed outcome."""

    outcome: SimpleNamespace

    def __init__(self, firewall: object, executor: object) -> None:
        pass

    async def execute(self, sql: str, **kwargs: object) -> SimpleNamespace:
        return type(self).outcome


async def _run_sql_with(monkeypatch: pytest.MonkeyPatch, outcome: SimpleNamespace) -> list[dict] | None:
    _StubService.outcome = outcome
    monkeypatch.setattr(main, "SqlExecutionService", _StubService)
    index = main._build_value_index(object(), object())
    return await index._run_sql("SELECT DISTINCT x AS v FROM t", "ns", "ds", {"roles": ["r"]})


async def test_value_index_run_sql_failed_read_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = SimpleNamespace(ok=False, status=SqlExecutionStatus.ERROR, rows=[], column_types={}, error="timeout")
    assert await _run_sql_with(monkeypatch, failed) is None


async def test_value_index_run_sql_successful_read_returns_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = SimpleNamespace(
        ok=True, status=SqlExecutionStatus.OK, rows=[{"v": "yoga"}], column_types={"v": "varchar"}, error=None
    )
    assert await _run_sql_with(monkeypatch, ok) == [{"v": "yoga"}]
