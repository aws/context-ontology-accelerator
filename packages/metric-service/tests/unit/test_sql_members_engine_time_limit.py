# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On members reads, the engine's own time limit is ``timeout``, observed.

A PostgreSQL ``query_canceled`` (SQLSTATE 57014) or a Trino ``EXCEEDED_TIME_LIMIT``, raised directly or wrapped by a
driver, is read by tier1's structured check (``_engine_timeout``): ``timeout`` with ``remoteCancellation: observed``
and 1 answer execution, as on measure and count reads. Any other engine failure stays ``engine_error``.
"""

from __future__ import annotations

from typing import Any

import pytest

from .test_evaluate_metrics_boundaries import _sql_catalog
from .test_evaluate_metrics_sql_members import _call, _handle
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


def _bare(body: dict[str, Any]) -> dict[str, Any]:
    """A refusal without its ``message`` (every refusal says why; these tests pin the code and the counters)."""
    return {k: v for k, v in body.items() if k != "message"}


class _EngineError(Exception):
    def __init__(self, **codes: str) -> None:
        super().__init__("engine says no")
        for name, value in codes.items():
            setattr(self, name, value)


class _DriverError(Exception):
    """A driver wrapper that keeps the engine's error as ``orig`` (as SQLAlchemy does)."""

    def __init__(self, orig: BaseException) -> None:
        super().__init__("wrapped")
        self.orig = orig


class _Failing:
    def __init__(self, error: BaseException) -> None:
        self.error, self.statements = error, []  # type: ignore[var-annotated]

    async def execute(self, sql: str, **_: Any) -> Any:
        self.statements.append(sql)
        raise self.error


ERRORS = {
    "postgres-57014": _EngineError(sqlstate="57014"),
    "trino-limit": _EngineError(error_name="EXCEEDED_TIME_LIMIT"),
    "wrapped-postgres": _DriverError(_EngineError(sqlstate="57014")),
}


@pytest.mark.parametrize("name", sorted(ERRORS))
def test_the_engine_time_limit_is_an_observed_timeout(name: str) -> None:
    _sql_catalog()
    body, executor = _handle(_call([("app", "youtube", "0.5", False)], maxMembers=10), _Failing(ERRORS[name]))
    assert _bare(body) == {
        "status": "refused",
        "code": "timeout",
        "answerExecutions": 1,
        "remoteCancellation": "observed",
    }
    assert len(executor.statements) == 1


@pytest.mark.parametrize(
    "error", [_EngineError(sqlstate="42P01"), _EngineError(error_name="SYNTAX_ERROR"), RuntimeError("x")]
)
def test_any_other_engine_failure_stays_engine_error(error: BaseException) -> None:
    _sql_catalog()
    body, _ = _handle(_call([("app", "youtube", "0.5", False)], maxMembers=10), _Failing(error))
    assert _bare(body) == {"status": "refused", "code": "engine_error", "answerExecutions": 1}
