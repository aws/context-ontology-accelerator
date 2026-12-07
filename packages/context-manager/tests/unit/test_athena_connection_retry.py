# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A federated catalog's Glue connection that is still starting is retried, briefly; nothing else is.

A cold managed connection fails every query with HIVE_METASTORE_ERROR "... connection
status ... not found. Please wait until connection is ready" and clears within seconds.
``execute`` submits the same SQL again (Athena cannot resume a failed query), at most
three times in all and within ``timeout_seconds``. Any other failure is raised at once.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_serve.clients import athena as athena_module
from coa_serve.clients.athena import (
    AthenaConnectionNotReadyError,
    AthenaQueryError,
    AthenaQueryExecutor,
    AthenaTimeoutError,
)
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

COLD = (
    "HIVE_METASTORE_ERROR: The connection status for this connection was not found. "
    "Please wait until connection is ready"
)
_SQL = "SELECT 1 AS x"


def _failed(reason: str, error_type: int = 204, category: int = 1) -> dict[str, Any]:
    return {
        "QueryExecution": {
            "Status": {
                "State": "FAILED",
                "StateChangeReason": reason,
                "AthenaError": {"ErrorCategory": category, "ErrorType": error_type, "ErrorMessage": reason},
            }
        }
    }


_OK = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
_RESULTS = {
    "ResultSet": {
        "ResultSetMetadata": {"ColumnInfo": [{"Name": "x"}]},
        "Rows": [{"Data": [{"VarCharValue": "x"}]}, {"Data": [{"VarCharValue": "1"}]}],
    }
}


def _executor(*executions: dict[str, Any]) -> tuple[AthenaQueryExecutor, MagicMock]:
    with patch("boto3.client") as client:
        athena = MagicMock()
        client.return_value = athena
        executor = AthenaQueryExecutor(workgroup="wg")
    athena.start_query_execution.side_effect = [{"QueryExecutionId": f"q{i}"} for i in range(1, 10)]
    athena.get_query_execution.side_effect = list(executions)
    athena.get_query_results.return_value = _RESULTS
    executor._athena = athena
    executor._resolve_catalog_and_database = AsyncMock(
        return_value=athena_module._CatalogContext(catalog="", database="db")
    )
    executor._authorize_qualified_references = AsyncMock()
    return executor, athena


@pytest.fixture
def sleeps():
    """Record the waits instead of sleeping."""
    calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        calls.append(delay)

    with patch.object(athena_module.asyncio, "sleep", fake_sleep):
        yield calls


async def test_a_cold_connection_is_retried_and_then_answers(sleeps):
    executor, athena = _executor(_failed(COLD), _OK)
    with capture_logs() as logs:
        result = await executor.execute(_SQL, namespace="ns")
    assert result.rows == [{"x": "1"}]
    assert athena.start_query_execution.call_count == 2  # submitted again, same SQL
    first, second = (c.kwargs["QueryString"] for c in athena.start_query_execution.call_args_list)
    assert first == second
    assert sleeps == [2.0]
    assert [e["attempt"] for e in logs if e["event"] == "athena_connection_not_ready_retry"] == [1]


async def test_retry_revalidates_source_and_refuses_when_it_starts_leaving(sleeps):
    executor, athena = _executor(_failed(COLD), _OK)
    active = athena_module._CatalogContext(catalog="cat", database="db")
    executor._resolve_catalog_and_database.side_effect = [
        active,
        AthenaQueryError("source is not queryable"),
    ]

    with pytest.raises(AthenaQueryError, match="not queryable"):
        await executor.execute(_SQL, namespace="ns", data_source_id="source-1")

    assert athena.start_query_execution.call_count == 1


async def test_retries_stop_after_three_attempts_and_raise_the_not_ready_error(sleeps):
    executor, athena = _executor(_failed(COLD), _failed(COLD), _failed(COLD), _OK)
    with capture_logs() as logs, pytest.raises(AthenaConnectionNotReadyError):
        await executor.execute(_SQL, namespace="ns")
    assert athena.start_query_execution.call_count == 3
    assert sleeps == [2.0, 4.0]
    assert any(e["event"] == "athena_connection_not_ready" and e["attempts"] == 3 for e in logs)


async def test_the_last_attempt_can_succeed(sleeps):
    executor, athena = _executor(_failed(COLD), _failed(COLD), _OK)
    result = await executor.execute(_SQL, namespace="ns")
    assert result.rows == [{"x": "1"}]
    assert athena.start_query_execution.call_count == 3
    assert sleeps == [2.0, 4.0]


async def test_a_missing_reason_is_not_the_not_ready_error():
    assert not athena_module._connection_not_ready(None)


async def test_the_not_ready_error_is_still_a_query_error_for_existing_callers(sleeps):
    executor, _ = _executor(_failed(COLD), _failed(COLD), _failed(COLD))
    with pytest.raises(AthenaQueryError):
        await executor.execute(_SQL, namespace="ns")


@pytest.mark.parametrize(
    "reason",
    [
        "SYNTAX_ERROR: line 1:8: mismatched input",
        "HIVE_METASTORE_ERROR: Table 'claims' does not exist",
        "HIVE_METASTORE_ERROR: Unable to access VPC provided in the connection",
        # A value from the SQL echoed in another error must not look transient.
        "INVALID_CAST_ARGUMENT: Cannot cast 'HIVE_METASTORE_ERROR: wait until connection is ready' to INT",
        "PERMISSION_DENIED: not authorized to perform glue:GetConnection",
        # The phrase inside a name a metastore error quotes is not the not-ready error.
        "HIVE_METASTORE_ERROR: Table 'claims_until the connection is ready' does not exist",
        "HIVE_METASTORE_ERROR: Schema 'connection is not ready' does not exist",
        # The whole not-ready message echoed inside another error is not the not-ready error.
        "INVALID_CAST_ARGUMENT: Cannot cast 'HIVE_METASTORE_ERROR: Please wait until connection is ready' to INT",
    ],
    ids=[
        "syntax",
        "metastore-missing-table",
        "metastore-vpc",
        "echoed-text",
        "permission",
        "quoted-name",
        "quoted-phrase",
        "echoed-full",
    ],
)
async def test_any_other_failure_is_raised_at_once(sleeps, reason):
    executor, athena = _executor(_failed(reason, error_type=1301, category=2))
    with pytest.raises(AthenaQueryError) as raised:
        await executor.execute(_SQL, namespace="ns")
    assert not isinstance(raised.value, AthenaConnectionNotReadyError)
    assert athena.start_query_execution.call_count == 1
    assert sleeps == []


async def test_a_cancelled_query_with_the_same_text_is_not_retried(sleeps):
    cancelled = {"QueryExecution": {"Status": {"State": "CANCELLED", "StateChangeReason": COLD}}}
    executor, athena = _executor(cancelled)
    with pytest.raises(AthenaQueryError):
        await executor.execute(_SQL, namespace="ns")
    assert athena.start_query_execution.call_count == 1


async def test_athenas_own_timeout_is_not_retried(sleeps):
    executor, athena = _executor(_failed("EXCEEDED_TIME_LIMIT: Query timed out", error_type=206))
    with pytest.raises(AthenaTimeoutError):
        await executor.execute(_SQL, namespace="ns")
    assert athena.start_query_execution.call_count == 1


@pytest.mark.parametrize(
    "reason",
    [
        COLD,
        "HIVE_METASTORE_ERROR: Please wait until the connection is ready",
        "hive_metastore_error: connection is not ready yet",
        "  HIVE_METASTORE_ERROR: The connection is not ready",
        "HIVE_METASTORE_ERROR: com.amazonaws.services.glue.model.EntityNotFoundException: "
        "Please wait until connection is ready",
    ],
)
def test_the_not_ready_reasons(reason):
    assert athena_module._connection_not_ready(reason)


@pytest.mark.parametrize(("left_s", "retried"), [(3.1, True), (2.9, False)])
async def test_a_retry_needs_the_wait_and_one_more_second_left(sleeps, left_s, retried):
    executor, athena = _executor(_failed(COLD), _OK)
    now = {"t": 0.0}

    async def fail_with_time_left(query_id: str, timeout_seconds: int) -> None:
        now["t"] = 10.0 - left_s  # the attempt used up all but left_s of a 10 s budget
        raise AthenaConnectionNotReadyError(COLD)

    executor._wait_for_completion = fail_with_time_left
    with (
        patch.object(athena_module.time, "perf_counter", lambda: now["t"]),
        pytest.raises(AthenaConnectionNotReadyError),
    ):
        await executor.execute(_SQL, namespace="ns", timeout_seconds=10)
    # With 3.1 s left the 2 s wait fits once; with 2.9 s it does not fit at all.
    assert athena.start_query_execution.call_count == (2 if retried else 1)
    assert sleeps == ([2.0] if retried else [])


async def test_the_first_attempt_keeps_the_full_timeout_and_a_retry_gets_what_is_left(sleeps):
    executor, _ = _executor(_failed(COLD), _OK)
    waits: list[int] = []
    real = executor._wait_for_completion

    async def record(query_id: str, timeout_seconds: int) -> None:
        waits.append(timeout_seconds)
        await real(query_id, timeout_seconds)

    executor._wait_for_completion = record
    await executor.execute(_SQL, namespace="ns", timeout_seconds=30)
    assert waits[0] == 30 and 1 <= waits[1] <= 30


async def test_a_different_failure_on_the_retry_is_raised_with_the_federation_hint(sleeps):
    executor, athena = _executor(_failed(COLD), _failed("Insufficient permissions to execute the query", 1500, 2))
    executor._resolve_catalog_and_database = AsyncMock(
        return_value=athena_module._CatalogContext(catalog="fedcat", database="public")
    )
    with pytest.raises(AthenaQueryError) as raised:
        await executor.execute(_SQL, namespace="ns")
    assert not isinstance(raised.value, AthenaConnectionNotReadyError)
    assert "lambda:InvokeFunction" in str(raised.value)
    assert athena.start_query_execution.call_count == 2


async def test_a_failed_resubmit_is_raised_not_retried(sleeps):
    # Throttling on the API call itself is botocore's retry policy, not this one.
    executor, athena = _executor(_failed(COLD))
    athena.start_query_execution.side_effect = [{"QueryExecutionId": "q1"}, RuntimeError("ThrottlingException")]
    with pytest.raises(RuntimeError, match="Throttling"):
        await executor.execute(_SQL, namespace="ns")
    assert athena.start_query_execution.call_count == 2


def test_an_empty_reason_is_not_the_not_ready_error():
    assert not athena_module._connection_not_ready("")
