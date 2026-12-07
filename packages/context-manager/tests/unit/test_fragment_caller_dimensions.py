# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A caller's ``options.dimensions`` is never dropped by the Tier-1 fragment path."""

from __future__ import annotations

import pytest
from coa_serve.models import InvokeRequest
from coa_serve.tier1.metric_resolver import MetricMatch

from tests.unit.test_orchestrator_fragment import _fragment_orch

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_a_question_with_caller_dimensions_is_not_answered_by_a_fragment_query_without_them() -> None:
    orch = _fragment_orch()
    orch._metric_resolver.match.return_value = MetricMatch(found=False)
    req = InvokeRequest(
        query="how many members listen to jazz", namespace="demo", options={"dimensions": {"country": "NO"}}
    )
    await orch.resolve(req)
    for call in orch._query_executor.execute.call_args_list:
        sql = call.args[0]
        assert ".genre = 'jazz'" not in sql or "'NO'" in sql, sql
    orch._metric_resolver.match.assert_awaited()


@pytest.mark.asyncio
async def test_the_same_question_without_caller_dimensions_still_answers_at_tier1() -> None:
    orch = _fragment_orch()
    resp = await orch.resolve(InvokeRequest(query="how many members listen to jazz", namespace="demo"))
    assert resp.result.tier == 1
    assert ".genre = 'jazz'" in orch._query_executor.execute.call_args.args[0]
