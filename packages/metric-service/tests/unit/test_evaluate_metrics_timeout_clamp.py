# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At the handler, ``timeoutMs`` is clamped as Smithy documents it.

"The caller's time budget in milliseconds, clamped to 1000-29000; absent means 29000." So 0 and a negative value
are 1000, never the absent 29000; above 29000 is 29000. The transport timeout the one statement is submitted with
shows the budget (whole seconds, rounded up).
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_handler import CALL, CELLS, PG_ITEM, ROUTE, _governed, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


class _Recording:
    def __init__(self) -> None:
        self.timeouts: list[int] = []

    async def execute(self, sql: str, **kwargs: Any) -> QueryResult:
        self.timeouts.append(kwargs["timeout_seconds"])
        return QueryResult(rows=[CELLS], columns=list(CELLS), row_count=1, truncated=False)


def _submitted_timeout(budget: Any) -> int:
    _governed()
    executor = _Recording()
    body = {**CALL} if budget is None else {**CALL, "timeoutMs": budget}
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(body)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        answer = json.loads(evaluate_metrics.handler(event, None)["body"])
    assert answer["status"] == "ok", answer
    [timeout] = executor.timeouts
    return timeout


@pytest.mark.parametrize(
    ("budget", "seconds"),
    [(None, 29), (0, 1), (-5, 1), (500, 1), (1000, 1), (2500, 3), (29000, 29), (60000, 29)],
)
def test_the_caller_budget_is_clamped_to_1000_29000(budget: Any, seconds: int) -> None:
    assert _submitted_timeout(budget) == seconds
