# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from dataclasses import replace

import pytest
from coa_serve.models import InvokeRequest
from coa_serve.tier1.metric_types import Filter, FragmentMetric, MetricParameter, Op, ParamType

from .test_orchestrator_fragment import _DEF, _fragment_orch

pytestmark = pytest.mark.unit


def _cohort(genre: str):
    fragment = FragmentMetric(
        name=f"{genre}_fans",
        filters=(Filter("m.genre", Op.EQ, value=genre), Filter("m.score", Op.GTE, param="minimum")),
        parameters={"minimum": MetricParameter("minimum", ParamType.NUMBER, default=0.5)},
        presets={"love": {"minimum": 0.8}},
    )
    return replace(_DEF, metric_id=genre, name=fragment.name, fragment=fragment, synonyms=["fans of"])


@pytest.mark.parametrize(
    ("question", "threshold"),
    [
        ("how many members love reality", "0.8"),
        ("give me fans of reality", "0.5"),
        ("how many members love drama", None),
        ("give me fans of", None),
    ],
)
async def test_shared_phrase_uses_the_fixed_sql_filter_and_threshold(question: str, threshold: str | None) -> None:
    orch = _fragment_orch((_cohort("comedy"), _cohort("reality")))
    await orch.resolve(InvokeRequest(query=question, namespace="demo"))
    if threshold is None:
        orch._query_executor.execute.assert_not_awaited()
    else:
        orch._query_executor.execute.assert_awaited_once()
        sql = orch._query_executor.execute.await_args.args[0]
        assert f".score >= CAST('{threshold}' AS DECIMAL" in sql and ".genre = 'reality'" in sql and "comedy" not in sql
