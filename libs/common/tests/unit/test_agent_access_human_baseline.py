# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
from pathlib import Path

import pytest
from coa_common.principal_keys import build_principal_keys

pytestmark = pytest.mark.unit

_BASELINE = json.loads(
    (Path(__file__).resolve().parents[4] / "tests/fixtures/agent_access_human_baseline.json").read_text()
)


def test_human_user_and_group_principal_keys_remain_unchanged() -> None:
    identity = _BASELINE["humanIdentity"]

    assert (
        build_principal_keys(
            user_id=identity["userId"],
            email=identity["email"],
            groups=identity["groups"],
        )
        == _BASELINE["expectedPrincipalKeys"]
    )
