# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""In Tier 1, the structured call never falls back.

Every outcome of EvaluateMetrics other than success is a typed refusal: a refusal, a guard denial, an engine time
limit, the call's deadline passing in flight, an engine error or a malformed result. The engine sees at most the
one guarded statement, never a retry or a second statement, and the wire body carries the code. tier1 has no
fallback hook to call (``fallbacks`` is a constant 0), so the submissions are what this pins. The handler's
recording seam (no Tier 2 or Tier 3 invocation) and its deadline_exhausted (0 executions) are metric-service's
(test_evaluate_metrics_no_fallback.py); this is tier1's half.
"""

from __future__ import annotations

import asyncio

import pytest
from coa_serve.clients.athena import AthenaTimeoutError
from coa_serve.tier1.metric_evaluate import answer_to_wire, evaluate_metrics
from coa_serve.tier1.metric_types import RefusalReason

from .test_metric_evaluate import _firewall, _jazz_request
from .test_metric_read_sql import CATALOG

pytestmark = pytest.mark.unit

_REQUEST = _jazz_request(metrics=["sum_amount"])


async def _rows(_sql: str) -> list[dict[str, object]]:
    return [{"sum_value": "not a number", "value_count": 1, "row_count": 1, "fact_count": 1}]


async def _engine_error(_sql: str) -> list[dict[str, object]]:
    raise RuntimeError("engine failed")


async def _athena_limit(_sql: str) -> list[dict[str, object]]:
    raise AthenaTimeoutError("Athena query q FAILED: Query timed out", remote_cancelled=True)


async def _slow(_sql: str) -> list[dict[str, object]]:
    await asyncio.sleep(5)
    return []


class _Submissions:
    def __init__(self, engine) -> None:
        self.engine = engine
        self.statements: list[str] = []

    async def __call__(self, sql: str) -> list[dict[str, object]]:
        self.statements.append(sql)
        return await self.engine(sql)


_OUTCOMES = {
    "refusal": (_jazz_request(metrics=["no_such_metric"]), _rows, _firewall, None, RefusalReason.UNKNOWN_METRIC),
    "guard_denial": (_REQUEST, _rows, lambda _sql: "denied by the firewall", None, RefusalReason.GUARD_DENIED),
    "engine_time_limit": (_REQUEST, _athena_limit, _firewall, None, RefusalReason.TIMEOUT),
    "deadline_in_flight": (_REQUEST, _slow, _firewall, 0.05, RefusalReason.TIMEOUT),
    "engine_error": (_REQUEST, _engine_error, _firewall, None, RefusalReason.ENGINE_ERROR),
    "malformed_result": (_REQUEST, _rows, _firewall, None, RefusalReason.MALFORMED_RESULT),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("request_", "execute", "guard", "deadline", "code"), _OUTCOMES.values(), ids=_OUTCOMES.keys())
async def test_every_non_success_outcome_is_typed_and_never_falls_back(
    request_: dict, execute, guard, deadline: float | None, code: RefusalReason
) -> None:
    engine = _Submissions(execute)
    result = await evaluate_metrics(request_, CATALOG, engine, guard=guard, deadline_s=deadline)
    assert result.answer is None and result.refusal is not None and result.refusal.reason is code, result.refusal
    assert engine.statements == ([result.sql] if result.answer_executions else [])
    assert result.answer_executions <= 1 and result.fallbacks == 0
    wire = answer_to_wire(result)
    assert wire["status"] == "refused" and wire["code"] == str(code)
