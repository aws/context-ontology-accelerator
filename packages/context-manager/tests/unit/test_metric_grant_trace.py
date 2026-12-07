# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Tier 1 authorization backstop never exposes a forbidden metric in a trace."""

import json
from types import SimpleNamespace

import pytest
from coa_serve.exceptions import AccessDeniedError
from coa_serve.orchestrator import Orchestrator
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit


def test_denied_metric_trace_and_exception_are_generic() -> None:
    trace = TraceCollector()
    match = SimpleNamespace(metric_id="private-id", metric_name="private-metric")
    with pytest.raises(AccessDeniedError) as refused:
        Orchestrator._enforce_allowed_metrics(
            Orchestrator.__new__(Orchestrator), match, {"allowedMetrics": []}, "NS", trace, 0
        )
    text = json.dumps(trace.steps_serializable) + refused.value.reason
    assert "private-metric" not in text and "private-id" not in text
    assert refused.value.reason == "Access denied"
