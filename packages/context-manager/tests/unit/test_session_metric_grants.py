# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stored answers must not bypass a caller's current metric restrictions."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from coa_serve import main
from coa_serve.exceptions import GrantUnreadableError
from coa_serve.role_resolver import ResolvedProfile
from coa_serve.schema_visibility import FULL_VISIBILITY

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

OLD = [
    {"role": "user", "content": "What is the result?"},
    {
        "role": "assistant",
        "content": "Private metric cost is 987654",
        "metadata": {"queryUsed": "SELECT private_sql", "resultRows": [{"cost": 987654}]},
    },
]


@pytest.fixture
def replay(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(main, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(main, "_orchestrator", SimpleNamespace(schema_visibility=Mock(return_value=FULL_VISIBILITY)))
    monkeypatch.setattr(main, "extract_jwt_identity", lambda _: ("caller", "caller@example.com", []))
    manager = SimpleNamespace(get_rich_history_page=AsyncMock(return_value=(OLD, len(OLD), False)))
    metadata = SimpleNamespace(
        validate_ownership=AsyncMock(return_value=True),
        get_session_namespace=AsyncMock(return_value="ns"),
        get_recent_for_namespace=AsyncMock(return_value=SimpleNamespace(session_id="session", title="User query")),
    )
    monkeypatch.setattr(main, "_session_manager", manager)
    monkeypatch.setattr(main, "_session_metadata", metadata)
    resolver = Mock()
    monkeypatch.setattr(main, "resolve_profile", resolver)
    return resolver


async def _replay(action: str) -> dict:
    payload = {
        "action": action,
        "namespace": "ns",
        "sessionId": "session",
        "profile": {"userId": "forged", "allowedMetrics": ["cost"]},
    }
    responses = [response async for response in main.invoke(payload)]
    assert len(responses) == 1
    return responses[0]


@pytest.mark.parametrize("action", ["getSessionHistory", "getRecentSession"])
@pytest.mark.parametrize("allowed", [[], ["revenue"]])
async def test_restricted_current_grant_withholds_old_unattributed_metric_answers(
    action: str, allowed: list[str], replay: Mock
) -> None:
    replay.return_value = ResolvedProfile(user_id="caller", groups=[], allowed_metrics=allowed)
    response = await _replay(action)
    rendered = json.dumps(response)
    assert response["statusCode"] == 200
    assert "cost" not in rendered and "987654" not in rendered and "private_sql" not in rendered
    assert response["messages"][0] == OLD[0]  # caller-authored text is not a stored metric answer
    assert replay.call_args.args[0] == "caller"


@pytest.mark.parametrize("action", ["getSessionHistory", "getRecentSession"])
async def test_failed_current_grant_read_never_replays_old_metric_content(action: str, replay: Mock) -> None:
    replay.side_effect = GrantUnreadableError("grant unavailable")
    response = await _replay(action)
    rendered = json.dumps(response)
    assert response["statusCode"] == 503
    assert "cost" not in rendered and "987654" not in rendered and "private_sql" not in rendered


@pytest.mark.parametrize("action", ["getSessionHistory", "getRecentSession"])
async def test_current_unrestricted_grant_preserves_history(action: str, replay: Mock) -> None:
    replay.return_value = ResolvedProfile(user_id="caller", groups=[])
    response = await _replay(action)
    assert response["messages"] == OLD


async def test_resumed_model_context_excludes_old_answers_under_current_restriction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SimpleNamespace(create_or_resume=AsyncMock(return_value=("session", OLD)))
    monkeypatch.setattr(main, "_session_manager", manager)
    monkeypatch.setattr(main, "_session_metadata", None)
    _, history = await main._setup_streaming_session(
        {"sessionId": "session"}, "caller", "ns", "New question", profile={"allowedMetrics": ["revenue"]}
    )
    rendered = json.dumps(history)
    assert "cost" not in rendered and "987654" not in rendered and "private_sql" not in rendered
    assert OLD[0] in history
