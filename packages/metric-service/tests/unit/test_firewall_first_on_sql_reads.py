# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every compiled SQL read passes the SQL firewall before it runs.

Members reads (segments only, and with a filter) and count reads (with and without a filter) on the affinity data:
the firewall sees exactly the statement that then runs, before it runs, and a denial is ``guard_denied`` with
0 answer executions and nothing submitted.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.sql_firewall import UnsafeSQLError

from .test_evaluate_metrics_boundaries import _sql_catalog, _SqliteExecutor
from .test_evaluate_metrics_handler import PG_ITEM, ROUTE, _Sources
from .test_evaluate_metrics_language_neutral import BODIES
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


def _bare(body: dict[str, Any]) -> dict[str, Any]:
    """A refusal without its ``message`` (every refusal says why; these tests pin the code and the counters)."""
    return {k: v for k, v in body.items() if k != "message"}


LAKESIDE = [{"dimension": "housemates.dma", "operator": "equals", "values": ["Lakeside"]}]
READS = {
    "members": BODIES["members"],
    "members_filtered": {**BODIES["members"], "filters": LAKESIDE},
    "count": BODIES["count"],
    "count_filtered": {**BODIES["count"], "filters": LAKESIDE},
}


class _Firewall:
    def __init__(self, log: list[tuple[str, str]], deny: bool) -> None:
        self.log, self.deny = log, deny

    def validate(self, sql: str, dialect: str = "") -> None:
        self.log.append(("firewall", sql))
        if self.deny:
            raise UnsafeSQLError("denied by policy")


class _Executor(_SqliteExecutor):
    def __init__(self, log: list[tuple[str, str]]) -> None:
        super().__init__()
        self.log = log

    async def execute(self, sql: str, **kwargs: Any) -> QueryResult:
        self.log.append(("execute", sql))
        return await super().execute(sql, **kwargs)


def _read(name: str, deny: bool) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    _sql_catalog(dma_filterable=True)
    log: list[tuple[str, str]] = []
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=_Executor(log)),
        patch.object(evaluate_metrics, "_firewall", return_value=_Firewall(log, deny)),
    ):
        response = evaluate_metrics.handler({**event, "body": json.dumps(READS[name])}, None)
    return json.loads(response["body"]), log


@pytest.mark.parametrize("name", sorted(READS))
def test_the_firewall_sees_the_statement_before_it_runs(name: str) -> None:
    body, log = _read(name, deny=False)
    assert body["status"] == "ok", body
    assert [step for step, _ in log] == ["firewall", "execute"] and log[0][1] == log[1][1], log


@pytest.mark.parametrize("name", sorted(READS))
def test_a_firewall_denial_is_final_with_nothing_run(name: str) -> None:
    body, log = _read(name, deny=True)
    assert _bare(body) == {"status": "refused", "code": "guard_denied", "answerExecutions": 0}
    assert [step for step, _ in log] == ["firewall"]
