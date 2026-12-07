# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The deployed graph route logs why it did not answer: the refusal's stage and code, or the failure's class.

A Neptune 403 or 5xx comes back as a typed engine_error refusal, and a Lambda bundle without neptune's entry point
as unsupported_kind; neither reached the logs before. The logs carry the stage, the code and the exception class,
never the refusal message or the exception text, which can hold the engine's reply or query data.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from coa_metric_graph.neptune_executor import HttpResponse, NeptuneConfigError, failure
from coa_metric_graph.remote_engine import EngineFailure
from coa_metrics.api import graph_source
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

FILES = (Path("segments.yaml"), Path("sources.json"), Path("measures.json"))
REQUEST = {"segments": [{"segment": "west"}], "metrics": ["member_count"]}
SECRET = "403 Forbidden: member https://example.test/id/42"


@pytest.fixture(autouse=True)
def deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "metric-api")


def entry(result: Any) -> SimpleNamespace:
    def evaluate_graph(*_args: object, **_kwargs: object) -> Any:
        if isinstance(result, Exception):
            raise result
        return result

    return SimpleNamespace(evaluate_graph=evaluate_graph)


def route_events(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in log.items() if k != "log_level"} for log in logs if log["event"].startswith("graph_")]


def test_an_engine_refusal_is_logged_with_its_stage_and_code_but_not_its_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = {"status": "refused", "stage": "execution", "code": "engine_error", "message": SECRET}
    monkeypatch.setattr(graph_source, "_deployed_entry_point", lambda: entry(refused))
    with capture_logs() as logs:
        answer = graph_source.evaluate_graph(FILES, REQUEST)
    assert answer == {"status": "refused", "code": "engine_error", "answerExecutions": 1}
    assert route_events(logs) == [{"event": "graph_route_refused", "stage": "execution", "code": "engine_error"}]
    assert SECRET not in repr(logs)


def engine_refusal(cause: Exception) -> dict[str, str]:
    """The refusal the deployed entry point returns for an engine failure, as remote_engine words it."""
    message = f"The query engine failed ({cause})"
    return {"status": "refused", "stage": "execution", "code": "engine_error", "message": message}


@pytest.mark.parametrize(
    ("cause", "fields"),
    [
        (
            failure(HttpResponse(403, b'{"code": "AccessDeniedException", "detail": "' + SECRET.encode() + b'"}')),
            {"engine_status": 403, "engine_code": "AccessDeniedException"},
        ),
        (failure(HttpResponse(503, b"<html>" + SECRET.encode() + b"</html>")), {"engine_status": 503}),
        (EngineFailure("connection failed (TimeoutError)"), {"engine_cause": "TimeoutError"}),
    ],
    ids=["403 with a Neptune code", "503 without one", "connection failure"],
)
def test_an_engine_failure_is_logged_with_its_http_status_and_neptune_code(
    monkeypatch: pytest.MonkeyPatch, cause: Exception, fields: dict[str, object]
) -> None:
    """A 403 (IAM), a 5xx and a lost connection all refuse engine_error; the log says which, never the reply."""
    monkeypatch.setattr(graph_source, "_deployed_entry_point", lambda: entry(engine_refusal(cause)))
    with capture_logs() as logs:
        graph_source.evaluate_graph(FILES, REQUEST)
    assert route_events(logs) == [
        {"event": "graph_route_refused", "stage": "execution", "code": "engine_error", **fields}
    ]
    assert SECRET not in repr(logs)


def test_a_missing_entry_point_is_logged_with_its_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> Any:
        raise ImportError("No module named 'coa_metric_graph.deployed'", name="coa_metric_graph.deployed")

    monkeypatch.setattr(graph_source, "_deployed_entry_point", missing)
    with capture_logs() as logs:
        answer = graph_source.evaluate_graph(FILES, REQUEST)
    assert answer == {"status": "refused", "code": "unsupported_kind", "answerExecutions": 0}
    assert route_events(logs) == [
        {
            "event": "graph_route_unavailable",
            "code": "unsupported_kind",
            "cause": "ImportError",
            "module": "coa_metric_graph.deployed",
        }
    ]


def test_a_neptune_configuration_error_is_logged_with_its_class_not_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph_source, "_deployed_entry_point", lambda: entry(NeptuneConfigError(SECRET)))
    with capture_logs() as logs, pytest.raises(graph_source.GraphRouteUnavailable):
        graph_source.evaluate_graph(FILES, REQUEST)
    assert route_events(logs) == [{"event": "graph_route_not_configured", "cause": "NeptuneConfigError"}]
    assert SECRET not in repr(logs)


def test_another_value_error_is_not_reported_as_a_missing_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph_source, "_deployed_entry_point", lambda: entry(ValueError("a bug")))
    with capture_logs() as logs, pytest.raises(ValueError, match="a bug"):
        graph_source.evaluate_graph(FILES, REQUEST)
    assert route_events(logs) == []


def test_an_answer_logs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    answered = {"status": "ok", "value": 3, "query": "SELECT ..."}
    monkeypatch.setattr(graph_source, "_deployed_entry_point", lambda: entry(answered))
    with capture_logs() as logs:
        assert graph_source.evaluate_graph(FILES, REQUEST)["status"] == "ok"
    assert route_events(logs) == []


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (NeptuneConfigError("COA_GRAPH_NEPTUNE_ENDPOINT is unset"), "the deployed graph route is not configured"),
        (ValueError("a bug"), "the graph compiler failed"),
    ],
)
def test_compile_metrics_tells_a_missing_configuration_from_a_compiler_failure(
    monkeypatch: pytest.MonkeyPatch, error: Exception, message: str
) -> None:
    def compile_graph(*_args: object, **_kwargs: object) -> Any:
        raise error

    monkeypatch.setattr(graph_source, "_deployed_entry_point", lambda: SimpleNamespace(compile_graph=compile_graph))
    with pytest.raises(graph_source.GraphRouteUnavailable, match=message):
        graph_source.compile_graph(FILES, REQUEST)
