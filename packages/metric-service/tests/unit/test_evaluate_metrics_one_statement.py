# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Each admitted read submits exactly one guarded statement, once.

For a members, a count and an ungrouped measure read on the SQL route: the executor is called exactly once, with
text byte-identical to the one statement the firewall guarded; an engine failure is one attempt, never retried;
and the text "LIMIT 1" inside a filter's string literal and a comment-like "-- LIMIT 2" reach the engine unchanged.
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

from .test_evaluate_metrics_filters import _households, _metrics_with_allowed_filters
from .test_evaluate_metrics_handler import CELLS, PG_ITEM, ROUTE, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


class _GuardedFirewall(SQLFirewall):
    """The real firewall, recording every statement it guards."""

    def __init__(self) -> None:
        super().__init__(cedar_authorizer=NullCedarAuthorizer())
        self.guarded: list[str] = []

    def validate(self, sql: str, dialect: str = "trino") -> None:
        self.guarded.append(sql)
        super().validate(sql, dialect=dialect)


class _Engine:
    def __init__(self, rows: list[dict[str, Any]], fail: bool = False) -> None:
        self.rows, self.fail, self.submitted = rows, fail, []

    async def execute(self, sql: str, **_: Any) -> QueryResult:
        self.submitted.append(sql)
        if self.fail:
            raise RuntimeError("the engine failed")
        return QueryResult(
            rows=self.rows, columns=list(self.rows[0]) if self.rows else [], row_count=len(self.rows), truncated=False
        )


def _post(call: dict[str, Any], engine: _Engine) -> tuple[dict[str, Any], _GuardedFirewall]:
    firewall = _GuardedFirewall()
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=engine),
        patch.object(evaluate_metrics, "_firewall", return_value=firewall),
    ):
        body: dict[str, Any] = json.loads(evaluate_metrics.handler(event, None)["body"])
    return body, firewall


LITERAL = [{"dimension": "households.dma", "operator": "equals", "values": ["LIMIT 1 -- LIMIT 2"]}]
STATUS = [{"dimension": "orders.status", "operator": "equals", "values": ["LIMIT 1 -- LIMIT 2"]}]
READS = {
    "members": ({"entity": "household", "read": "members", "maxMembers": 5, "filters": LITERAL}, [{"member": "h1"}]),
    "count": ({"entity": "household", "read": "count", "filters": LITERAL}, [{"member_count": 1}]),
    "measure": ({"entity": "customer", "metrics": ["spend"], "filters": STATUS}, [CELLS]),
}


def _declare(call: dict[str, Any]) -> None:
    (_households if call["entity"] == "household" else _metrics_with_allowed_filters)()


@pytest.mark.parametrize(("call", "rows"), READS.values(), ids=READS)
def test_an_admitted_read_submits_its_one_guarded_statement_once(
    call: dict[str, Any], rows: list[dict[str, Any]]
) -> None:
    _declare(call)
    engine = _Engine(rows)
    body, firewall = _post(call, engine)
    assert body["answerExecutions"] == 1, body
    assert len(engine.submitted) == 1 and engine.submitted == firewall.guarded[-1:], (
        engine.submitted,
        firewall.guarded,
    )
    assert "'LIMIT 1 -- LIMIT 2'" in engine.submitted[0]


@pytest.mark.parametrize(("call", "rows"), READS.values(), ids=READS)
def test_an_engine_failure_is_one_attempt_never_retried(call: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    _declare(call)
    engine = _Engine(rows, fail=True)
    body, _ = _post(call, engine)
    assert (body["status"], body["answerExecutions"], len(engine.submitted)) == ("refused", 1, 1), body
