# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every EvaluateMetrics outcome other than success is typed and final; Tier 2 and Tier 3 never run.

The recording seam wraps every Tier 2 and Tier 3 entry point serve has. A structured call has no request
text to fall back with, so no outcome may invoke any of them.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.evaluate_metrics_response_content import EvaluateMetricsResponseContent
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.athena import AthenaQueryError, AthenaTimeoutError
from coa_serve.orchestrator import Orchestrator
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.nl_to_sql.agentic_strategy import AgenticStrategy
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError
from coa_serve.tier2.strategy import StructuredQueryTier
from coa_serve.tier3.agentic.controller import ReasoningController
from coa_serve.tier3.agentic.retriever import AgenticRetriever
from coa_serve.tier3.knowledge_retriever import KnowledgeRetriever
from coa_serve.tier3.synthesizer import Synthesizer

from .test_evaluate_metrics_handler import CALL, CELLS, PG_ITEM, _event, _Executor, _governed, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

ENTRY_POINTS = [
    (Orchestrator, "resolve"),
    (StructuredQueryTier, "resolve"),
    (NLtoSQLStrategy, "resolve"),
    (AgenticStrategy, "resolve"),
    (KnowledgeRetriever, "resolve"),
    (AgenticRetriever, "resolve"),
    (ReasoningController, "run_one_loop"),
    (Synthesizer, "synthesize"),
    (Synthesizer, "synthesize_stream"),
]


def _recorder(invoked: list[str], name: str) -> Any:
    def record(*_: Any, **__: Any) -> Any:
        invoked.append(name)
        raise AssertionError(f"{name} was invoked by a structured call")

    return record


@pytest.fixture
def tier23() -> Iterator[list[str]]:
    """Every Tier 2 / Tier 3 invocation, by entry point."""
    invoked: list[str] = []
    patches = [patch.object(cls, attr, _recorder(invoked, f"{cls.__name__}.{attr}")) for cls, attr in ENTRY_POINTS]
    for p in patches:
        p.start()
    yield invoked
    for p in patches:
        p.stop()


class _Raising:
    def __init__(self, error: BaseException) -> None:
        self.error, self.calls = error, 0

    async def execute(self, sql: str, **_: Any) -> Any:
        self.calls += 1
        raise self.error


class _DenyingFirewall:
    def validate(self, sql: str, dialect: str = "") -> None:
        raise UnsafeSQLError("denied by policy")


def _handle(
    executor: Any, firewall: Any = None, sources: _Sources | None = None, call: dict[str, Any] = CALL
) -> tuple[int, dict[str, Any]]:
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=sources or _Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(
            evaluate_metrics, "_firewall", return_value=firewall or SQLFirewall(cedar_authorizer=NullCedarAuthorizer())
        ),
    ):
        response = evaluate_metrics.handler(_event(call), None)
    return response["statusCode"], json.loads(response["body"])


def _refused(status: int, body: dict[str, Any], code: str, executions: int) -> None:
    assert (status, body["status"], body["code"], body["answerExecutions"]) == (200, "refused", code, executions)
    EvaluateMetricsResponseContent.model_validate(body)


def test_the_recording_seam_records(tier23: list[str]) -> None:
    with pytest.raises(AssertionError):
        asyncio.run(Orchestrator.resolve(None))  # type: ignore[arg-type]
    assert tier23 == ["Orchestrator.resolve"]
    tier23.clear()


def test_a_binder_refusal_is_final(tier23: list[str]) -> None:
    _governed()
    executor = _Executor([CELLS])
    _, body = _handle(executor, call={**CALL, "metrics": ["no_such_metric"]})
    assert (body["status"], body["answerExecutions"], executor.calls) == ("refused", 0, [])
    assert tier23 == []


def test_a_guard_denial_is_final(tier23: list[str]) -> None:
    _governed()
    executor = _Executor([CELLS])
    _refused(*_handle(executor, firewall=_DenyingFirewall()), "guard_denied", 0)
    assert executor.calls == [] and tier23 == []


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (TimeoutError(), "timeout"),
        (TimeoutError("read timed out"), "timeout"),
        (RuntimeError("engine"), "engine_error"),
    ],
)
def test_a_timeout_or_engine_error_is_final_after_one_submission(
    tier23: list[str], error: BaseException, code: str
) -> None:
    """A timeout is typed timeout since tier1 typed it (merged a7f6461); any other engine failure engine_error."""
    _governed()
    executor = _Raising(error)
    status, body = _handle(executor)
    _refused(status, body, code, 1)
    if code == "timeout":
        assert body["remoteCancellation"] == "unproven"
    assert executor.calls == 1 and tier23 == []


@pytest.mark.parametrize(
    ("error", "code", "cancellation"),
    [
        (AthenaTimeoutError("Athena query q FAILED: Query timed out", remote_cancelled=True), "timeout", "observed"),
        (AthenaTimeoutError("Athena query q timed out after 30s"), "timeout", "unproven"),
        (
            AthenaQueryError("Athena query FAILED: INVALID_CAST_ARGUMENT: Cannot cast 'EXCEEDED_TIME_LIMIT'"),
            "engine_error",
            None,
        ),
    ],
    ids=["engine-limit", "client-deadline", "echoed-token"],
)
def test_the_athena_clients_errors_reach_the_wire_typed(
    tier23: list[str], error: BaseException, code: str, cancellation: str | None
) -> None:
    """The client's remote_cancelled decides observed; an echoed token stays engine_error."""
    _governed()
    status, body = _handle(_Raising(error))
    _refused(status, body, code, 1)
    assert body.get("remoteCancellation") == cancellation and tier23 == []


def test_a_malformed_result_is_final(tier23: list[str]) -> None:
    _governed()
    executor = _Executor([{**CELLS, "sum_value": "not a number"}])
    _refused(*_handle(executor), "malformed_result", 1)
    assert len(executor.calls) == 1 and tier23 == []


def test_an_unregistered_source_is_a_typed_refusal(tier23: list[str]) -> None:
    _governed()
    executor = _Executor([CELLS])
    _refused(*_handle(executor, sources=_Sources({})), "invalid_dataset", 0)
    assert executor.calls == [] and tier23 == []


def test_a_registry_outage_is_503(tier23: list[str]) -> None:
    class _Down(_Sources):
        async def namespace_exists(self, namespace: str) -> bool | None:
            raise ConnectionError("registry down")

    _governed()
    executor = _Executor([CELLS])
    status, _ = _handle(executor, sources=_Down({}))
    assert status == 503 and executor.calls == [] and tier23 == []
