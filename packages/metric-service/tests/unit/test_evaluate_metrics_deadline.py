# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One monotonic deadline governs the whole structured request, at the handler.

``timeoutMs`` is clamped to [1000, 29000] ms (absent: 29000, the REST integration ceiling). The deadline
starts when the handler does; the lookups spend from it, the remaining budget is the transport's timeout,
and a budget exhausted before submission is ``deadline_exhausted`` with 0 submissions.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from decimal import InvalidOperation
from pathlib import Path
from time import monotonic as real_monotonic
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.evaluate_metrics_response_content import EvaluateMetricsResponseContent
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_graph import SOCCER_MOMS_INTO_JAZZ, _demo, declare_member
from .test_evaluate_metrics_handler import CALL, CELLS, PG_ITEM, ROUTE, _governed, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


class _Executor:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(self, sql: str, **kwargs: Any) -> QueryResult:
        self.calls.append(kwargs)
        return QueryResult(rows=[CELLS], columns=list(CELLS), row_count=1, truncated=False)


class _Clock:
    """The real monotonic clock plus ``step`` seconds more on every reading.

    The deadline's start is read through ``default_factory`` (the real clock); every later reading is
    real time plus the accumulated steps, so each one "spends" ``step`` seconds.
    """

    def __init__(self, step: float) -> None:
        self.offset, self.step = 0.0, step

    def __call__(self) -> float:
        self.offset += self.step
        return real_monotonic() + self.offset


@pytest.fixture
def clock() -> Iterator[_Clock]:
    fake = _Clock(0.0)
    with patch("coa_serve.deadline.time.monotonic", fake):
        yield fake


def _sql(call: dict[str, Any]) -> tuple[int, dict[str, Any], _Executor]:
    executor = _Executor()
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    return response["statusCode"], json.loads(response["body"]), executor


@pytest.mark.parametrize(
    ("timeout_ms", "budget_s"), [(None, 29), (5000, 5), (1, 1), (10**9, 29), (29000, 29), (1000, 1)]
)
def test_timeout_ms_is_clamped_and_the_transport_gets_the_remaining_budget(
    clock: _Clock, timeout_ms: int | None, budget_s: int
) -> None:
    _governed()
    call = CALL if timeout_ms is None else {**CALL, "timeoutMs": timeout_ms}
    status, body, executor = _sql(call)
    assert (status, body["status"], body["answerExecutions"]) == (200, "ok", 1)
    assert [c["timeout_seconds"] for c in executor.calls] == [budget_s]


def test_configured_rest_budget_reaches_sql_executor(monkeypatch, clock):
    monkeypatch.setenv("QUERY_INTEGRATION_TIMEOUT_S", "60")
    _governed()
    status, body, executor = _sql(CALL)
    assert (status, body["status"], body["answerExecutions"]) == (200, "ok", 1)
    assert [c["timeout_seconds"] for c in executor.calls] == [60]


MEMBERS = {"entity": CALL["entity"], "segments": [{"segment": "real"}], "read": "members", "maxMembers": 10}


@pytest.mark.parametrize("call", [CALL, MEMBERS], ids=["count", "members"])
def test_less_budget_than_the_decode_margin_is_deadline_exhausted_with_no_submission(
    clock: _Clock, call: dict[str, Any]
) -> None:
    """Nothing is submitted with a 0-second budget, so it is no execution and no timeout."""
    _governed()
    with patch.object(evaluate_metrics, "DECODE_MARGIN_S", 5.0):
        status, body, executor = _sql({**call, "timeoutMs": 1000})
    assert (status, body["status"], body["code"], body["answerExecutions"]) == (200, "refused", "deadline_exhausted", 0)
    assert executor.calls == []


def test_a_budget_spent_by_the_lookups_is_deadline_exhausted_with_no_submission(clock: _Clock) -> None:
    _governed()
    clock.step = 1.2  # the lookups take 1.2 s between the deadline's start and its first check
    status, body, executor = _sql({**CALL, "timeoutMs": 1000})
    assert (status, body["status"], body["code"], body["answerExecutions"]) == (200, "refused", "deadline_exhausted", 0)
    assert executor.calls == []


def test_the_graph_route_spends_the_same_deadline(tmp_path: Path, clock: _Clock) -> None:
    declare_member()
    ran: list[str] = []

    class _Runtime:
        def register_measures(self, *_: Any) -> None:
            return None

        def execute_measure(self, *_: Any, **__: Any) -> dict[str, Any]:
            ran.append("executed")
            return {"status": "ok", "value": 2, "query": "SELECT 2"}

    clock.step = 1.2
    env = {"COA_DEMO_GRAPH_CATALOG": str(_demo(tmp_path)), "COA_LOCAL_DEMO": "1"}
    event = {
        "httpMethod": "POST",
        "resource": ROUTE,
        "pathParameters": {"namespaceId": "N1"},
        "body": json.dumps({**SOCCER_MOMS_INTO_JAZZ, "timeoutMs": 1000}),
    }
    with (
        patch.dict("os.environ", env, clear=False),
        patch.object(
            evaluate_metrics,
            "_sources_registry",
            return_value=_Sources({"G1": {"sourceId": "G1", "sourceSubType": "RDF_SPARQL"}}),
        ),
        patch("coa_metrics.api.graph_source._runtime", return_value=_Runtime()),
    ):
        body = json.loads(evaluate_metrics.handler(event, None)["body"])
    assert (body["status"], body["code"], body["answerExecutions"]) == ("refused", "deadline_exhausted", 0)
    assert ran == []


def test_remote_cancellation_is_a_declared_output_member() -> None:
    """A generated-client caller sees whether cancellation was observed."""
    body = {"status": "refused", "code": "timeout", "answerExecutions": 1, "remoteCancellation": "unproven"}
    parsed = EvaluateMetricsResponseContent.model_validate(body)
    assert parsed.model_dump(by_alias=True, exclude_none=True)["remoteCancellation"] == "unproven"


@pytest.mark.asyncio
async def test_expiring_catalog_read_returns_and_starts_no_second_select(monkeypatch):
    import asyncio
    import threading
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from coa_metrics import governed_store
    from coa_serve.deadline import Deadline

    first_started, release, worker_done = threading.Event(), threading.Event(), threading.Event()
    read_catalog = evaluate_metrics._read_catalog

    def observed_catalog(*args):
        try:
            return read_catalog(*args)
        finally:
            worker_done.set()

    monkeypatch.setattr(evaluate_metrics, "_read_catalog", observed_catalog)
    selects = []

    def read(query):
        selects.append(query)
        first_started.set()
        assert release.wait(2)
        return []

    monkeypatch.setattr(governed_store, "_bindings", read)
    registry = SimpleNamespace(namespace_exists=AsyncMock(return_value=True))
    monkeypatch.setattr(evaluate_metrics, "_sources_registry", lambda: registry)
    task = asyncio.create_task(evaluate_metrics._evaluate("N1", {}, Deadline(0.15), ([], {}), lambda _: None))
    try:
        assert await asyncio.to_thread(first_started.wait, 1)
        answer = await asyncio.wait_for(task, 0.8)
        assert answer == evaluate_metrics.DEADLINE_EXHAUSTED
    finally:
        release.set()
    assert await asyncio.to_thread(worker_done.wait, 1)
    assert len(selects) == 1


@pytest.mark.real_metric_grants
def test_slow_grant_read_cannot_start_another_lookup_after_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from coa_metrics import metric_grant

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    profile_reads = []
    for_caller = metric_grant.for_caller

    def slow_declared(*_args: Any) -> frozenset[str]:
        entered.set()
        release.wait(2)
        return frozenset()

    def observed_grant(*args: Any) -> metric_grant.MetricGrant:
        try:
            return for_caller(*args)
        finally:
            finished.set()

    monkeypatch.setattr(metric_grant, "_allowed_metrics", slow_declared)
    monkeypatch.setattr(metric_grant, "data_profile", lambda *_: profile_reads.append(True))
    monkeypatch.setattr(metric_grant, "for_caller", observed_grant)
    event = {
        "resource": ROUTE,
        "pathParameters": {"namespaceId": "N1"},
        "requestContext": {"authorizer": {"sub": "fixture-reader"}},
        "headers": {"X-Coa-Query-Budget-Ms": "100"},
        "body": json.dumps(CALL),
    }
    try:
        result = evaluate_metrics.handler(event, None)
        assert entered.is_set() and not finished.is_set()
        assert result["statusCode"] == 503
        assert json.loads(result["body"])["message"] == "the metric catalog is unavailable; retry later"
    finally:
        release.set()
    assert finished.wait(1) and profile_reads == []


@pytest.mark.real_metric_grants
@pytest.mark.parametrize("handler", [evaluate_metrics.handler, evaluate_metrics.compile_handler])
@pytest.mark.parametrize("body", ["{", json.dumps(CALL)])
@pytest.mark.parametrize("authorizer,status", [({}, 403), ({"sub": "fixture-reader"}, 503)])
def test_an_expired_unresolved_grant_precedes_validation_and_execution(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[dict[str, Any], Any], dict[str, Any]],
    body: str,
    authorizer: dict[str, str],
    status: int,
) -> None:
    event = {
        "pathParameters": {"namespaceId": "N1"},
        "requestContext": {"authorizer": authorizer},
        "headers": {"X-Coa-Query-Budget-Ms": "0"},
        "body": body,
    }
    monkeypatch.setattr(evaluate_metrics, "_evaluate", lambda *_a, **_kw: pytest.fail("answer dispatch"))
    response = handler(event, None)
    assert response["statusCode"] == status
    message = json.loads(response["body"])["message"]
    assert message == ("Access denied" if status == 403 else "the metric catalog is unavailable; retry later")


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_non_json_timeout_is_a_validation_error_for_an_authorized_caller(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    event = {
        "pathParameters": {"namespaceId": "N1"},
        "body": '{"entity":"orders","timeoutMs":' + token + "}",
    }
    monkeypatch.setattr(evaluate_metrics, "_evaluate", lambda *_a, **_kw: pytest.fail("answer dispatch"))
    response = evaluate_metrics.handler(event, None)
    assert response["statusCode"] == 400
    assert json.loads(response["body"])["message"] == "Invalid JSON in request body"


def test_a_decimal_conversion_failure_is_a_body_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable_precision(token: str) -> None:
        raise InvalidOperation

    monkeypatch.setattr(evaluate_metrics, "Decimal", unavailable_precision)
    body, error = evaluate_metrics._exact_json_body({"body": '{"value": 1.5}'})
    assert body is None and error is not None
    assert (error["statusCode"], json.loads(error["body"])["message"]) == (400, "Invalid JSON in request body")
