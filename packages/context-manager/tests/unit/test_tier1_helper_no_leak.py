# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Main's no-leak trace details (CWE-209) hold in our shared Tier 1 metric helper.

The merge kept our Orchestrator._execute_metric_sql (the legacy and fragment paths share it). Main hardened the inline
code it replaced: a trace step carries only the exception type, never its message (which can name ARNs, hosts or
schema objects), and a cross-namespace denial surfaces a fixed policy reason instead of the executor's text.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.exceptions import DataSourceUnavailableError, NamespaceScopeDeniedError
from coa_serve.step_ids import StepId
from coa_serve.tier1.metric_types import MetricMatch
from coa_serve.tier2.sql_firewall import NamespaceSQLScopeError
from coa_serve.trace import TraceCollector

from .test_orchestrator import _make_orchestrator

pytestmark = pytest.mark.unit

SECRET = "arn:aws:rds:us-west-2:123456789012:cluster:secret-host"
MATCH = MetricMatch(found=True, metric_name="m", sql_template="SELECT 1", data_source_id="ds-1")


def _step(trace: TraceCollector, step: str):
    return next(s for s in trace.steps if s.step == step)


async def _run(orch, trace: TraceCollector):
    return await orch._execute_metric_sql(MATCH, "SELECT 1", {}, "ns-1", {}, trace, None, None)


async def test_a_firewall_error_step_names_only_the_error_type():
    orch = _make_orchestrator()
    orch._firewall = MagicMock()
    orch._firewall.evaluate.side_effect = RuntimeError(SECRET)
    trace = TraceCollector()
    assert await _run(orch, trace) is None
    assert _step(trace, StepId.T1_FIREWALL).detail == {"error": "RuntimeError"}


async def test_an_execution_error_step_names_only_the_error_type_and_timeout():
    orch = _make_orchestrator()
    orch._firewall = MagicMock()
    orch._firewall.evaluate.return_value = MagicMock(denied=False, authorized_sql="SELECT 1")
    orch._query_executor = MagicMock()
    orch._query_executor.execute = AsyncMock(side_effect=RuntimeError(SECRET))
    trace = TraceCollector()
    with pytest.raises(DataSourceUnavailableError):
        await _run(orch, trace)
    detail = _step(trace, StepId.T1_EXECUTE).detail
    assert SECRET not in str(detail)
    assert detail["error"] == "RuntimeError" and "timeoutSeconds" in detail


async def test_a_cross_namespace_denial_has_a_fixed_reason():
    orch = _make_orchestrator()
    orch._firewall = MagicMock()
    orch._firewall.evaluate.return_value = MagicMock(denied=False, authorized_sql="SELECT 1")
    cause = NamespaceSQLScopeError(f"table {SECRET} is outside ns-1")
    failure = RuntimeError(f"query failed: {SECRET}")
    failure.__cause__ = cause
    orch._query_executor = MagicMock()
    orch._query_executor.execute = AsyncMock(side_effect=failure)
    with pytest.raises(NamespaceScopeDeniedError) as caught:
        await _run(orch, TraceCollector())
    assert str(caught.value) == "Access denied: SQL reference is outside the requested namespace"
