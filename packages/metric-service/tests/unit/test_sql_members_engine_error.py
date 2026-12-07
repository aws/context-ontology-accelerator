# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A members read's engine failure is refused ``engine_error`` and leaves its cause in the logs.

The caller only sees the refusal code, so without a log line a broken source (a renamed column, a dropped table,
a driver bug) cannot be told apart from any other failure.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics.api import sql_members
from coa_serve.clients.athena import AthenaQueryError
from coa_serve.tier1 import metric_evaluate

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_an_engine_failure_is_refused_and_logged_with_its_cause() -> None:
    async def failing(sql: str, bound: int) -> Sequence[Mapping[str, object]]:
        raise RuntimeError('column "segment_key" does not exist')

    # The logger is replaced outright: structlog caches a module logger on first use, so capture_logs() would
    # see nothing here when another test bound it first.
    with patch.object(sql_members, "logger", MagicMock()) as logger:
        answer = await sql_members._run("SELECT DISTINCT k FROM t", 10, failing, lambda: 5.0, complete=True)
    assert answer["status"] == "refused" and answer["code"] == "engine_error"
    logged = [c for c in logger.warning.call_args_list if c.args[:1] == ("members_read_engine_error",)]
    assert len(logged) == 1
    assert logged[0].kwargs == {"error": "RuntimeError"}
    # The class only: an engine's message can name hosts, users and customer values.
    assert "segment_key" not in str(logger.mock_calls)


@pytest.mark.asyncio
async def test_a_source_the_metric_api_may_not_read_is_its_own_refusal_for_a_members_read_too() -> None:
    async def denied(sql: str, bound: int) -> Sequence[Mapping[str, object]]:
        raise AthenaQueryError(
            "Athena query FAILED: AccessDeniedException: User: arn:aws:sts::123456789012:assumed-role/r/fn is not "
            "authorized to perform: glue:GetTable on resource: arn:aws:glue:us-east-1:123456789012:database/salesdb"
        )

    with patch.object(metric_evaluate, "logger", MagicMock()) as logger:
        answer = await sql_members._run("SELECT DISTINCT k FROM t", 10, denied, lambda: 5.0, complete=True)
    assert answer["status"] == "refused" and answer["code"] == "source_access_denied"
    assert "metric_api_glue_databases" not in str(answer)
    (warned,) = [c for c in logger.warning.call_args_list if c.args[:1] == ("metric_evaluate_source_access_denied",)]
    assert warned.kwargs["database"] == "salesdb" and "metric_api_glue_databases" in warned.kwargs["setting"]
