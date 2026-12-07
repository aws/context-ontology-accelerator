# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EvaluateMetrics' Athena executor stops a query its deadline gave up on, so a timed-out call stops scanning."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics

pytestmark = pytest.mark.unit


def test_the_metric_apis_athena_executor_stops_a_query_it_gave_up_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evaluate_metrics, "_executor", None)
    monkeypatch.delenv("DATA_SOURCES_TABLE", raising=False)
    with patch("boto3.client"):
        executor = evaluate_metrics._query_executor()
    assert executor._athena._stop_on_timeout is True
