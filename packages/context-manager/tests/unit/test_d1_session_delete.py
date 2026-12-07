# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A session delete removes its AgentCore Memory record as well as its metadata, and nothing else.

Today serve's deleteSession deletes one DynamoDB metadata item (session_metadata.py delete); the session's turns, which
live only in AgentCore Memory (session.py append_turn: create_memory_session(actor "<user>/<namespace>") then
add_turns), survive until the Memory resource's 30-day expiry. The deleted-session test is red until the delete also
removes them. The fake below speaks the installed bedrock_agentcore MemorySessionManager's own method names
(create_memory_session, list_events, delete_event), so the fix can use the SDK as it is.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_serve.session import SessionManager

from .test_session_actions import (  # noqa: F401  (config and the admission bypass are fixtures)
    _bypass_namespace_admission,
    _invoke_collect,
    _make_context,
    agentcore_required,
    config,
)

USER, NAMESPACE = "user-sub-123", "11111111-1111-4111-8111-111111111111"
DELETED, KEPT = "sess-deleted", "sess-kept"


class _Memory:
    """An in-memory AgentCore Memory: events by (actor, session), with the SDK manager's own methods."""

    def __init__(self) -> None:
        self.events: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._next = 0

    def create_memory_session(self, actor_id: str, session_id: str) -> Any:
        memory, key = self, (actor_id, session_id)

        class _Session:
            def add_turns(self, messages: Any) -> None:
                memory._next += 1
                memory.events.setdefault(key, []).append({"eventId": f"ev-{memory._next}", "messages": messages})

            def get_last_k_turns(self, k: int, **_: Any) -> list[Any]:
                return []

            def list_events(self, **_: Any) -> list[dict[str, Any]]:
                return list(memory.events.get(key, []))

            def delete_event(self, event_id: str) -> None:
                memory.delete_event(actor_id, session_id, event_id)

        return _Session()

    def list_events(self, actor_id: str, session_id: str, **_: Any) -> list[dict[str, Any]]:
        return list(self.events.get((actor_id, session_id), []))

    def delete_event(self, actor_id: str, session_id: str, event_id: str) -> None:
        kept = [e for e in self.events.get((actor_id, session_id), []) if e["eventId"] != event_id]
        self.events[(actor_id, session_id)] = kept


@pytest.fixture
def memory():
    fake = _Memory()
    with (  # the Bedrock role session as test_session.py patches it: no real role, no AWS call
        patch("coa_serve.session.bedrock_session"),
        patch("coa_serve.session.MemorySessionManager", return_value=fake),
    ):
        yield fake


@pytest.fixture
def serve(config, memory):  # noqa: F811  (pytest injects the imported config fixture)
    import coa_serve.main as main_mod

    metadata = MagicMock()
    metadata.validate_ownership = AsyncMock(return_value=True)
    metadata.get_session_namespace = AsyncMock(return_value=NAMESPACE)
    metadata.delete = AsyncMock()
    main_mod._config, main_mod._orchestrator = config, MagicMock()
    main_mod._session_manager = SessionManager(memory_id="test-memory-id", region="us-east-1")
    main_mod._session_metadata = metadata
    yield main_mod
    main_mod._session_manager = None
    main_mod._session_metadata = None


async def _turns(sessions: SessionManager, session_id: str) -> None:
    await sessions.append_turn(USER, session_id, "how many households?", "15", namespace_id=NAMESPACE)


def _actor() -> str:
    return SessionManager._memory_actor(USER, NAMESPACE)


@agentcore_required
@pytest.mark.asyncio
@pytest.mark.unit
@patch("coa_serve.main._ensure_initialized", new=AsyncMock(return_value=None))
async def test_a_session_delete_removes_its_agentcore_memory_events(serve, memory) -> None:
    """RED today: deleteSession deletes the metadata item only; the Memory events of the session survive."""
    await _turns(serve._session_manager, DELETED)
    assert memory.list_events(_actor(), DELETED), "the fixture wrote no Memory events"
    result = await _invoke_collect({"action": "deleteSession", "sessionId": DELETED}, context=_make_context())
    assert (result["action"], result["statusCode"]) == ("sessionDeleted", 200)
    serve._session_metadata.delete.assert_awaited_once_with(USER, DELETED)
    assert memory.list_events(_actor(), DELETED) == [], "the deleted session's AgentCore Memory events survive"


@agentcore_required
@pytest.mark.asyncio
@pytest.mark.unit
@patch("coa_serve.main._ensure_initialized", new=AsyncMock(return_value=None))
async def test_a_session_delete_touches_no_other_session(serve, memory) -> None:
    """Another session of the same user and workspace keeps every event."""
    await _turns(serve._session_manager, DELETED)
    await _turns(serve._session_manager, KEPT)
    kept = memory.list_events(_actor(), KEPT)
    await _invoke_collect({"action": "deleteSession", "sessionId": DELETED}, context=_make_context())
    assert memory.list_events(_actor(), KEPT) == kept and kept


@agentcore_required
@pytest.mark.asyncio
@pytest.mark.unit
@patch("coa_serve.main._ensure_initialized", new=AsyncMock(return_value=None))
async def test_a_refused_delete_removes_nothing(serve, memory) -> None:
    """A delete by a non-owner is refused (404) and leaves the session's events and metadata alone."""
    serve._session_metadata.validate_ownership = AsyncMock(return_value=False)
    await _turns(serve._session_manager, DELETED)
    before = memory.list_events(_actor(), DELETED)
    result = await _invoke_collect({"action": "deleteSession", "sessionId": DELETED}, context=_make_context())
    assert result["statusCode"] == 404
    serve._session_metadata.delete.assert_not_awaited()
    assert memory.list_events(_actor(), DELETED) == before and before


class _PagedMemory(_Memory):
    """Lists at most ``max_results`` events per call, as AgentCore does; records the order of every write."""

    def __init__(self, log: list[str], fail_on: str | None = None) -> None:
        super().__init__()
        self.log, self.fail_on = log, fail_on

    def list_events(self, actor_id: str, session_id: str, max_results: int = 100, **_: Any) -> list[dict[str, Any]]:
        if self.fail_on == "list":
            raise RuntimeError("ListEvents failed")
        return list(self.events.get((actor_id, session_id), []))[:max_results]

    def delete_event(self, actor_id: str, session_id: str, event_id: str) -> None:
        if self.fail_on == "delete":
            raise RuntimeError("DeleteEvent failed")
        self.log.append("delete_event")
        super().delete_event(actor_id, session_id, event_id)


def _serve_with(memory: _PagedMemory, log: list[str], config: Any) -> Any:  # noqa: F811
    import coa_serve.main as main_mod

    metadata = MagicMock()
    metadata.validate_ownership = AsyncMock(return_value=True)
    metadata.get_session_namespace = AsyncMock(return_value=NAMESPACE)
    metadata.delete = AsyncMock(side_effect=lambda *a: log.append("metadata.delete"))
    main_mod._config, main_mod._orchestrator = config, MagicMock()
    with (
        patch("coa_serve.session.bedrock_session"),
        patch("coa_serve.session.MemorySessionManager", return_value=memory),
    ):
        main_mod._session_manager = SessionManager(memory_id="test-memory-id", region="us-east-1")
    main_mod._session_metadata = metadata
    return main_mod


def _seed(memory: _Memory, n: int) -> None:
    memory.events[(_actor(), DELETED)] = [{"eventId": f"ev-{i}"} for i in range(n)]


@agentcore_required
@pytest.mark.asyncio
@pytest.mark.unit
@patch("coa_serve.main._ensure_initialized", new=AsyncMock(return_value=None))
async def test_every_page_of_events_goes_before_the_metadata(config) -> None:  # noqa: F811
    """250 events over three pages are all deleted, and the metadata only after the last one."""
    log: list[str] = []
    memory = _PagedMemory(log)
    _seed(memory, 250)
    serve = _serve_with(memory, log, config)
    try:
        result = await _invoke_collect({"action": "deleteSession", "sessionId": DELETED}, context=_make_context())
    finally:
        serve._session_manager = serve._session_metadata = None
    assert result["statusCode"] == 200 and memory.events[(_actor(), DELETED)] == []
    assert log == ["delete_event"] * 250 + ["metadata.delete"]


@agentcore_required
@pytest.mark.asyncio
@pytest.mark.unit
@pytest.mark.parametrize("fail_on", ["list", "delete"])
@patch("coa_serve.main._ensure_initialized", new=AsyncMock(return_value=None))
async def test_a_memory_failure_is_503_and_keeps_the_metadata(config, fail_on: str) -> None:  # noqa: F811
    """A ListEvents or DeleteEvent failure answers 503 and leaves the metadata, so a retry can finish."""
    log: list[str] = []
    memory = _PagedMemory(log, fail_on=fail_on)
    _seed(memory, 3)
    serve = _serve_with(memory, log, config)
    try:
        result = await _invoke_collect({"action": "deleteSession", "sessionId": DELETED}, context=_make_context())
    finally:
        metadata, serve._session_manager, serve._session_metadata = serve._session_metadata, None, None
    assert (result["statusCode"], result["error"]) == (503, "ServiceUnavailableError")
    metadata.delete.assert_not_awaited()
    assert "metadata.delete" not in log
