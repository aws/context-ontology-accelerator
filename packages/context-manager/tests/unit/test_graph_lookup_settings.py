# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Optional graph lookups read bounded environment settings without changing other timeout defaults."""

from __future__ import annotations

import pytest
from coa_common import settings

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "raw,expected",
    [(None, 20.0), ("45.5", 45.5), ("abc", 20.0), ("0", 20.0), ("-3", 20.0), ("nan", 20.0), ("inf", 20.0)],
    ids=["unset", "valid", "abc", "zero", "negative", "nan", "inf"],
)
def test_env_seconds(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float) -> None:
    if raw is None:
        monkeypatch.delenv("X_TIMEOUT_S", raising=False)
    else:
        monkeypatch.setenv("X_TIMEOUT_S", raw)
    assert settings.env_seconds("X_TIMEOUT_S", 20.0) == expected


@pytest.mark.parametrize("raw,expected", [("0", 0), ("16", 16), ("bad", 4), ("-1", 4), ("1.5", 4), ("", 4)])
def test_non_negative_counts(monkeypatch: pytest.MonkeyPatch, raw: str, expected: int) -> None:
    monkeypatch.setenv("TEST_LOOKUP_COUNT", raw)
    assert settings.env_count("TEST_LOOKUP_COUNT", 4) == expected
