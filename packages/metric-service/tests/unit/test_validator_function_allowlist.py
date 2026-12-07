# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the metric validator's function allowlist enforcement."""

from __future__ import annotations

import pytest
from coa_metrics.validator import check_select_shape
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_policy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The refusal tests rely on the default policy (``enforce``); a stray
    # ``SQL_FUNCTION_POLICY=log`` in a developer shell or CI job must not turn
    # enforcement off and make every refusal test fail for an unrelated reason.
    monkeypatch.delenv("SQL_FUNCTION_POLICY", raising=False)


_DIALECTS = ["TRINO", "POSTGRESQL"]

_UNKNOWN_CALLS = [
    "SELECT foo_bar(amount) FROM t",
    "SELECT myschema.foo_bar(amount) FROM t",
]


@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize("sql", _UNKNOWN_CALLS)
def test_check_select_shape_refuses_unlisted_functions(dialect: str, sql: str) -> None:
    error = check_select_shape(sql, dialect)
    assert error is not None
    assert "not in the SQL function allowlist" in error
    assert "foo_bar" in error


@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) AS total FROM orders",
        "SELECT lower(name), coalesce(status, 'x') FROM orders",
        "SELECT CAST(id AS VARCHAR), round(total, 2), date_trunc('day', ts) FROM orders",
        "SELECT RANK() OVER (ORDER BY total) FROM orders",
    ],
)
def test_check_select_shape_accepts_common_functions(dialect: str, sql: str) -> None:
    assert check_select_shape(sql, dialect) is None


def test_dangerous_functions_still_rejected() -> None:
    error = check_select_shape("SELECT pg_read_file('/etc/passwd')", "POSTGRESQL")
    assert error is not None
    assert "forbidden function" in error


def test_tsql_legacy_nolock_hint_still_passes() -> None:
    # Governed by the table-source rules, not the function allowlist.
    assert check_select_shape("SELECT * FROM orders (NOLOCK)", "TSQL") is None


def test_log_mode_lets_unlisted_function_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SQL_FUNCTION_POLICY", "log")
    with capture_logs() as logs:
        assert check_select_shape("SELECT foo_bar(amount) FROM t", "TRINO") is None
    # The call that WOULD be refused is logged so operators can collect it.
    events = [e for e in logs if e.get("event") == "metric_sql_function_not_in_allowlist"]
    assert len(events) == 1, logs
    assert events[0]["function"] == "foo_bar"
    assert events[0]["policy"] == "log"


def test_log_mode_still_rejects_dangerous_functions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SQL_FUNCTION_POLICY", "log")
    error = check_select_shape("SELECT pg_read_file('/etc/passwd')", "POSTGRESQL")
    assert error is not None
    assert "forbidden function" in error
