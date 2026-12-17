# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At the SQL handler, a metric read never runs with a supplied qualifier dropped.

A time range on a metric with no time dimension is ``time_not_queryable`` and a single undeclared groupBy is
``undeclared_dimension``, each with nothing submitted; the same call without the qualifier is answered, so a
handler that dropped the qualifier would answer instead of refusing. A groupBy and a time range the metric can apply
reach its one statement, and the answer is grouped.
"""

from __future__ import annotations

from typing import Any

import pytest

from .refusal_words import ANY_REASON
from .test_evaluate_metrics_handler import CALL, _call, _Executor, _governed
from .test_evaluate_metrics_operators_and_numbers import _handle
from .test_evaluate_metrics_qualified_question import QUESTION, ROWS, _namespace
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

QUALIFIED: list[tuple[dict[str, Any], str]] = [
    ({"timeRange": {"start": "2026-01-01", "end": "2026-02-01"}}, "time_not_queryable"),
    ({"timeRange": {"period": "last_quarter"}}, "time_not_queryable"),
    ({"groupBy": [{"field": "orders.nosuch"}]}, "undeclared_dimension"),
]


@pytest.mark.parametrize(("qualifier", "code"), QUALIFIED)
def test_a_qualifier_the_metric_cannot_apply_is_refused_with_nothing_run(qualifier: dict[str, Any], code: str) -> None:
    _governed()
    response, body, executor, _ = _call({**CALL, **qualifier})
    assert (response["statusCode"], body) == (
        200,
        {"status": "refused", "code": code, "message": ANY_REASON, "answerExecutions": 0},
    )
    assert executor.calls == []


def test_without_the_qualifier_the_same_read_is_answered() -> None:
    _governed()
    _, body, executor, _ = _call(CALL)
    assert (body["status"], len(executor.calls)) == ("ok", 1)


def test_a_group_by_and_time_range_the_metric_applies_reach_its_one_statement() -> None:
    _namespace()
    executor = _Executor(ROWS)
    _, body, _ = _handle({k: v for k, v in QUESTION.items() if k != "filters"}, executor=executor)
    [(sql, *_)] = executor.calls
    assert body["status"] == "ok" and [g["key"] for g in body["groups"]] == ["store", "web"], body
    assert "GROUP BY" in sql and "channel" in sql and "2026-07-01" in sql and "2026-10-01" in sql, sql
