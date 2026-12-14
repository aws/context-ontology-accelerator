# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The runtime session id: the web app's and the MCP server's derivation, so a user's requests share one microVM."""

from __future__ import annotations

import base64
import json

import pytest
from coa_common.runtime_session import SESSION_ID_MAX_LENGTH, SESSION_ID_MIN_LENGTH, runtime_session_id

pytestmark = pytest.mark.unit


def _jwt(claims: dict) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.sig"


def test_matches_the_web_app_and_mcp_derivation() -> None:
    assert runtime_session_id(_jwt({"sub": "noahpaig"})) == "008-noahpaig".ljust(33, "0")
    uuid_sub = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
    assert runtime_session_id(_jwt({"sub": uuid_sub})) == "036-" + uuid_sub
    assert runtime_session_id(_jwt({"sub": "00u1a2b3c4d5e6f7g8h9"})) == "020-00u1a2b3c4d5e6f7g8h9000000000"


def test_one_user_one_session_across_tokens_and_padding_does_not_collide_users() -> None:
    assert runtime_session_id(_jwt({"sub": "u1", "exp": 1})) == runtime_session_id(_jwt({"sub": "u1", "exp": 2}))
    assert runtime_session_id(_jwt({"sub": "noah"})) != runtime_session_id(_jwt({"sub": "noah0"}))


def test_the_id_is_within_agentcores_bounds() -> None:
    assert len(runtime_session_id(_jwt({"sub": "u"})) or "") == SESSION_ID_MIN_LENGTH
    assert runtime_session_id(_jwt({"sub": "a" * 253})) is None
    assert len(runtime_session_id(_jwt({"sub": "a" * 252})) or "") == SESSION_ID_MAX_LENGTH


@pytest.mark.parametrize(
    "token",
    [
        "opaque-token",
        "a.!!!.c",
        "a.W10.c",
        _jwt({"iss": "x"}),
        _jwt({"sub": ""}),
        _jwt({"sub": "é"}),
        _jwt({"sub": 7}),
        _jwt({"sub": "auth0|abc"}),
        _jwt({"sub": "a@b.example"}),
        _jwt({"sub": "a\nb"}),
        _jwt({"sub": "a b"}),
    ],
)
def test_no_usable_sub_names_no_session(token: str) -> None:
    assert runtime_session_id(token) is None
