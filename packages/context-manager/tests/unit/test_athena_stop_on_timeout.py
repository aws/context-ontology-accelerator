# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An executor that opts in stops the Athena query its wait gave up on, so the query does not run on unseen.

The client's poll deadline and a cancelled wait both leave the query running in Athena. With ``stop_on_timeout`` the
executor asks Athena to stop it, in the background and best-effort: a failed stop is logged, and the caller sees the
same timeout or cancellation either way. A query Athena ended itself is not stopped again, and an executor that does
not opt in never stops one. Serve's executor opts in, so an abandoned Tier 1 or Tier 2 query stops scanning too.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_serve import main
from coa_serve.clients.athena import AthenaQueryExecutor, AthenaTimeoutError
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

RUNNING = {"State": "RUNNING"}
ENGINE_TIMED_OUT = {
    "State": "FAILED",
    "StateChangeReason": "Query timed out",
    "AthenaError": {"ErrorCategory": 1, "ErrorType": 206, "ErrorMessage": "Query timed out"},
}


def _executor(status: dict[str, Any], **kwargs: Any) -> tuple[AthenaQueryExecutor, MagicMock]:
    with patch("boto3.client") as client:
        athena = MagicMock()
        client.return_value = athena
        athena.get_query_execution.return_value = {"QueryExecution": {"Status": status}}
        executor = AthenaQueryExecutor(**kwargs)
    executor._athena = athena
    return executor, athena


async def _stopped(athena: MagicMock) -> list[Any]:
    for _ in range(100):
        if athena.stop_query_execution.called:
            break
        await asyncio.sleep(0.02)
    return athena.stop_query_execution.call_args_list


async def test_a_wait_that_reaches_its_deadline_stops_the_query() -> None:
    executor, athena = _executor(RUNNING, stop_on_timeout=True)
    with pytest.raises(AthenaTimeoutError) as raised:
        await executor._wait_or_stop("qid-1", 0)
    assert raised.value.remote_cancelled is False
    assert [c.kwargs for c in await _stopped(athena)] == [{"QueryExecutionId": "qid-1"}]


async def test_a_cancelled_wait_stops_the_query() -> None:
    executor, athena = _executor(RUNNING, stop_on_timeout=True)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(executor._wait_or_stop("qid-2", 30), 0.1)
    assert [c.kwargs for c in await _stopped(athena)] == [{"QueryExecutionId": "qid-2"}]


async def test_a_failed_stop_is_logged_and_the_caller_still_sees_the_timeout() -> None:
    executor, athena = _executor(RUNNING, stop_on_timeout=True)
    athena.stop_query_execution.side_effect = RuntimeError("AccessDeniedException")
    with capture_logs() as logs:
        with pytest.raises(AthenaTimeoutError):
            await executor._wait_or_stop("qid-3", 0)
        await _stopped(athena)
        await asyncio.sleep(0.05)
    assert {"event": "athena_stop_failed", "query_id": "qid-3", "error": "RuntimeError", "log_level": "warning"} in logs


async def test_a_query_athena_ended_itself_is_not_stopped_again() -> None:
    executor, athena = _executor(ENGINE_TIMED_OUT, stop_on_timeout=True)
    with pytest.raises(AthenaTimeoutError):
        await executor._wait_or_stop("qid-4", 30)
    await asyncio.sleep(0.1)
    athena.stop_query_execution.assert_not_called()


async def test_an_executor_that_does_not_opt_in_never_stops_a_query() -> None:
    executor, athena = _executor(RUNNING)
    with pytest.raises(AthenaTimeoutError):
        await executor._wait_or_stop("qid-5", 0)
    await asyncio.sleep(0.1)
    athena.stop_query_execution.assert_not_called()


def test_serves_athena_executor_stops_a_query_it_gave_up_on() -> None:
    calls = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(main)))
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "AthenaQueryExecutor"
    ]
    stops = [ast.literal_eval(kw.value) for call in calls for kw in call.keywords if kw.arg == "stop_on_timeout"]
    assert calls and stops == [True] * len(calls)


async def test_cancelled_submission_stops_when_athena_returns_the_id() -> None:
    executor, athena = _executor(RUNNING, stop_on_timeout=True)
    entered, release = threading.Event(), threading.Event()

    def start(**kwargs: Any) -> dict[str, str]:
        entered.set()
        assert release.wait(5)
        return {"QueryExecutionId": "late-id"}

    athena.start_query_execution.side_effect = start
    task = asyncio.create_task(executor._start_query("SELECT 1", "db", "workgroup"))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert [c.kwargs for c in await _stopped(athena)] == [{"QueryExecutionId": "late-id"}]


async def test_success_returned_after_the_poll_deadline_is_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, athena = _executor(RUNNING)
    now = [0.0]
    monkeypatch.setattr("coa_serve.clients.athena.time.perf_counter", lambda: now[0])

    def late_success(**kwargs: Any) -> dict[str, Any]:
        now[0] = 4.0
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

    athena.get_query_execution.side_effect = late_success
    with pytest.raises(AthenaTimeoutError):
        await executor._wait_for_completion("query-id", 1)
