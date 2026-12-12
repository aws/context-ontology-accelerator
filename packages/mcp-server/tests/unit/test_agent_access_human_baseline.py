# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
from pathlib import Path

import pytest
from coa_mcp.auth.claims import extract_caller_identity

from .conftest import create_test_token

pytestmark = pytest.mark.unit

_BASELINE = json.loads(
    (Path(__file__).resolve().parents[4] / "tests/fixtures/agent_access_human_baseline.json").read_text()
)


def test_human_jwt_remains_the_governing_mcp_identity() -> None:
    expected = _BASELINE["humanIdentity"]
    token = create_test_token(
        user_id=expected["userId"],
        email=expected["email"],
        roles=expected["groups"],
        agent_id=expected["agentMetadata"],
    )

    identity = extract_caller_identity(f"Bearer {token}")

    assert identity.user_id == expected["userId"]
    assert identity.email == expected["email"]
    assert identity.roles == expected["groups"]
    assert identity.agent_id == expected["agentMetadata"]
