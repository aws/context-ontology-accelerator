# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Restored plans recheck authority before lookups, mutation or old diagnostics."""

from unittest.mock import Mock

import pytest
from coa_metrics.api import import_worker
from coa_metrics.metric_grant import MetricGrant

from .test_import_replay_v2 import _payload

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("allowed", [[], ["revenue"]])
def test_restored_plan_refuses_every_ungranted_target_before_any_lookup(
    allowed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    neptune = Mock()
    writer = Mock(side_effect=AssertionError("ungranted restored plan reached a writer"))
    monkeypatch.setattr(import_worker, "_writer", writer)
    grant = MetricGrant("ImportOsi", "ns-1", frozenset(allowed), True)
    result = import_worker._apply_offset_plan("ns-1", _payload(), neptune, job_id="job-1", grant=grant)
    assert result == (0, 0, ["created: Access denied", "updated: Access denied", "invalid: Access denied"], [])
    writer.assert_not_called()
    assert neptune.mock_calls == []


def test_token_cleanup_does_not_mutate_an_ungranted_restored_target() -> None:
    neptune = Mock()
    grant = MetricGrant("ImportOsi", "ns-1", frozenset(), True)
    import_worker._release_created("ns-1", _payload(), "job-1", neptune, accounted=True, grant=grant)
    neptune.release_token.assert_not_called()
