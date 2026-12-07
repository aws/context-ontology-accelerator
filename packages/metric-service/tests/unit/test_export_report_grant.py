# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A restricted export report reads and counts only readable objects."""

from unittest.mock import Mock

import pytest
from coa_metrics import export_report
from coa_metrics.metric_grant import MetricGrant

from .test_allowed_metrics import _metric

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("allowed", [[], ["revenue"]])
def test_restricted_report_never_enumerates_hidden_metric_names(
    allowed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    neptune = Mock()
    neptune.list_metric_names.side_effect = AssertionError("hidden catalog enumerated")
    neptune.get_metrics_bulk.return_value = [_metric(n) for n in allowed]
    monkeypatch.setattr(export_report, "MetricNeptuneClient", lambda: neptune)
    grant = MetricGrant("Export", "NS", frozenset(allowed), True)
    stored, hidden = export_report._metric_store("NS", grant)
    assert stored == dict.fromkeys(allowed, "legacy_metric")
    assert hidden == set()
    neptune.list_metric_names.assert_not_called()
    if allowed:
        neptune.get_metrics_bulk.assert_called_once_with("NS", names=allowed)
    else:
        neptune.get_metrics_bulk.assert_not_called()
