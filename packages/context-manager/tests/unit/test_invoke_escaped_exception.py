# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""No exception leaves serve's entrypoint, and a field of the wrong type is a 400 before anything reads it.

bedrock-agentcore answers an exception that escapes an entrypoint with its own event: the exception's text (which can
hold a role or memory ARN), its type and no ``statusCode``. The data layer and the MCP server tell that event apart
by its shape; serve answers with one fixed 500 instead, so none of its text reaches a caller or the audit.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest
import structlog
from botocore.exceptions import ClientError
from coa_serve import main

pytestmark = pytest.mark.unit

_ARN = "arn:aws:bedrock-agentcore:us-east-1:123456789012:memory/m-secret"


def _denied() -> ClientError:
    return ClientError({"Error": {"Code": "AccessDeniedException", "Message": f"not allowed on {_ARN}"}}, "ListEvents")


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A signed-in caller, a ready service, and a session history read that is denied with the memory's ARN."""
    monkeypatch.setattr(main, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(main, "_ensure_query_path_initialized", AsyncMock())
    monkeypatch.setattr(main, "_orchestrator", SimpleNamespace())
    monkeypatch.setattr(main, "extract_jwt_identity", lambda _: ("caller", "caller@example.com", []))
    manager = SimpleNamespace(get_rich_history_page=AsyncMock(side_effect=_denied()))
    metadata = SimpleNamespace(
        validate_ownership=AsyncMock(return_value=True), get_session_namespace=AsyncMock(return_value="ns")
    )
    monkeypatch.setattr(main, "_session_manager", manager)
    monkeypatch.setattr(main, "_session_metadata", metadata)
    return manager


async def _answer(payload: object) -> list:
    return [event async for event in main.invoke(payload, None)]


_HISTORY = {"action": "getSessionHistory", "sessionId": "session", "namespace": "ns", "requestId": "req-1"}


@pytest.mark.asyncio
async def test_an_exception_an_action_lets_escape_is_one_500_that_names_none_of_it(serve: SimpleNamespace) -> None:
    with structlog.testing.capture_logs() as logs:
        events = await _answer(dict(_HISTORY))
    assert events == [{"error": "InternalError", "message": "Request failed", "requestId": "req-1", "statusCode": 500}]
    [failed] = [entry for entry in logs if entry["event"] == "invoke_failed"]
    assert (failed["error_type"], failed["error_code"]) == ("ClientError", "AccessDeniedException")
    assert "m-secret" not in repr(logs)


@pytest.mark.asyncio
async def test_a_streaming_caller_gets_that_500_as_a_typed_error_event(serve: SimpleNamespace) -> None:
    [event] = await _answer({**_HISTORY, "stream": True})
    assert (event["type"], event["requestId"], event["payload"]) == (
        "error",
        "req-1",
        {"error": "InternalError", "message": "Request failed", "statusCode": 500},
    )
    assert "m-secret" not in json.dumps(event)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "named"),
    [
        ({"namespace": 7}, "namespace"),
        ({"namespace": ["ns"]}, "namespace"),
        ({"profile": ["admin"]}, "profile"),
        ({"profile": "admin"}, "profile"),
        ({"cursor": "next"}, "cursor"),
        ({"cursor": None}, "cursor"),
        ({"limit": [5]}, "limit"),
    ],
)
async def test_a_field_of_the_wrong_type_is_a_400_that_names_it(
    serve: SimpleNamespace, fields: dict, named: str
) -> None:
    [event] = await _answer({**_HISTORY, **fields})
    assert (event["statusCode"], event["error"], [d["field"] for d in event["details"]]) == (
        400,
        "ValidationError",
        [named],
    )
    serve.get_rich_history_page.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{"profile": None}, {"namespace": None}, {"cursor": "2", "limit": 3}])
async def test_a_null_or_a_number_s_digits_is_read_as_before(serve: SimpleNamespace, fields: dict) -> None:
    serve.get_rich_history_page.side_effect = None
    serve.get_rich_history_page.return_value = ([], 0, False)
    [event] = await _answer({**_HISTORY, **fields})
    assert event["statusCode"] == 200, event


def test_over_http_an_escaping_exception_is_serve_s_500_not_the_sdk_s_event(serve: SimpleNamespace) -> None:
    from starlette.testclient import TestClient

    response = TestClient(main.app).post("/invocations", json=_HISTORY)
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events == [{"error": "InternalError", "message": "Request failed", "requestId": "req-1", "statusCode": 500}]


def test_the_sdk_s_event_for_an_escaped_exception_has_the_shape_its_readers_check() -> None:
    """The data layer (``_escaped_exception``) and the MCP server (``_raise_for_cm_error``) take an event with no
    ``statusCode`` and no ``result`` but an ``error_type`` and a string ``error`` for this event. An upgrade of
    bedrock-agentcore that changes the shape fails here."""
    from bedrock_agentcore.runtime import BedrockAgentCoreApp
    from starlette.testclient import TestClient

    app = BedrockAgentCoreApp()

    @app.entrypoint
    async def failing(payload: dict, context: object = None):
        yield {"type": "step"}
        raise _denied()

    response = TestClient(app).post("/invocations", json={"query": "q"})
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[0] == {"type": "step"}
    assert events[1] == {"error": ANY, "error_type": "ClientError", "message": ANY}
    assert isinstance(events[1]["error"], str) and "statusCode" not in events[1] and "result" not in events[1]
