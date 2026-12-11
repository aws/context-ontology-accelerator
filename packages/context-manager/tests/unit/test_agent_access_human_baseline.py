# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
from pathlib import Path

import pytest
from coa_serve.identity import resolve_principal

pytestmark = pytest.mark.unit

_BASELINE = json.loads(
    (Path(__file__).resolve().parents[4] / "tests/fixtures/agent_access_human_baseline.json").read_text()
)


def test_verified_human_identity_cannot_be_overridden_by_request_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOW_BODY_IDENTITY", raising=False)
    expected = _BASELINE["humanIdentity"]

    user_id, groups = resolve_principal(
        _BASELINE["attackerControlledProfile"],
        expected["userId"],
        expected["email"],
        expected["groups"],
    )

    assert user_id == expected["userId"]
    assert groups == expected["groups"]


def test_request_profile_establishes_no_identity_without_verified_jwt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOW_BODY_IDENTITY", raising=False)

    assert resolve_principal(_BASELINE["attackerControlledProfile"], "", "", []) == ("", [])
