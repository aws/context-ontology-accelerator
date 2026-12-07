# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""In report mode, EvaluateMetrics counts what strict mode would hide only for an answer it would warn on.

The grant is read for the shadow warnings, which only an ``ok`` answer within its deadline gets. A refused answer
names no metric back, so it must not log ``metric_grant_would_hide`` or emit ``MetricGrantWouldHide``: those
signals measure what turning strict mode on would change, and a refusal would not change.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from coa_metrics import metric_grant
from coa_metrics.api import evaluate_metrics
from coa_serve.deadline import Deadline

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

NS = "N1"
REPORT_ONLY = metric_grant.MetricGrant(
    surface="EvaluateMetrics", namespace=NS, allowed=frozenset({"other"}), strict=False
)


@pytest.fixture
def evaluate(monkeypatch: pytest.MonkeyPatch):
    emitted: list[str] = []

    async def catalog(*_: Any, **__: Any) -> object:
        return object()

    async def no_graph_files(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(evaluate_metrics, "_demo_files", lambda namespace: (None, False))
    monkeypatch.setattr(evaluate_metrics, "_namespace_catalog", catalog)
    monkeypatch.setattr(evaluate_metrics, "_route_serves_groups", lambda *_: False)
    monkeypatch.setattr(evaluate_metrics, "_registered_graph_files", no_graph_files)
    monkeypatch.setattr(evaluate_metrics, "shadow_warnings", lambda *_: [])
    monkeypatch.setattr(metric_grant, "emit_metric", lambda namespace, name, *_, **__: emitted.append(name))

    async def run(answer: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
        async def answered(*_: Any, **__: Any) -> dict[str, Any]:
            return answer

        monkeypatch.setattr(evaluate_metrics, "_answer", answered)
        # The logger is replaced outright: structlog caches a module logger on first use, so capture_logs()
        # would see nothing here when another test bound it first.
        logger = MagicMock()
        monkeypatch.setattr(metric_grant, "logger", logger)
        await evaluate_metrics._evaluate(
            NS, {"metrics": ["revenue"]}, Deadline(budget_s=29), {}, lambda serves: None, None, REPORT_ONLY
        )
        return [c for c in logger.warning.call_args_list if c.args[:1] == ("metric_grant_would_hide",)], emitted

    return run


@pytest.mark.asyncio
async def test_a_refused_answer_counts_nothing_strict_mode_would_hide(evaluate) -> None:
    logged, emitted = await evaluate({"status": "refused", "code": "timeout", "answerExecutions": 1})
    assert logged == [] and "MetricGrantWouldHide" not in emitted


@pytest.mark.asyncio
async def test_an_ok_answer_still_counts_what_strict_mode_would_hide(evaluate) -> None:
    logged, emitted = await evaluate({"status": "ok", "value": "1", "answerExecutions": 1})
    assert len(logged) == 1 and emitted.count("MetricGrantWouldHide") == 1
