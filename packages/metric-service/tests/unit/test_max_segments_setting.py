# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``COA_MAX_SEGMENTS`` sets one call's segment limit; an unreadable value keeps the default, and says so."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from coa_metrics.api import evaluate_metrics

pytestmark = pytest.mark.unit


def test_a_readable_value_is_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COA_MAX_SEGMENTS", "12")
    assert evaluate_metrics._max_segments() == 12


@pytest.mark.parametrize("value", ["eight", "8.5", ""])
def test_an_unreadable_value_keeps_the_default_and_logs_it(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("COA_MAX_SEGMENTS", value)
    log = MagicMock()
    with patch.object(evaluate_metrics, "logger", log):
        assert evaluate_metrics._max_segments() == evaluate_metrics.DEFAULT_MAX_SEGMENTS
    log.warning.assert_called_once_with(
        "max_segments_unreadable", value=value, default=evaluate_metrics.DEFAULT_MAX_SEGMENTS
    )
