# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A JSON boolean filter is answered end to end on the SQL route, to the hand count.

Ten households in an in-process SQLite table (h01-h06 vip): ``vip equals [true]`` counts 6, ``[false]`` 4,
``notEquals [true]`` 4 and the legacy ``eq true`` 6, with the Smithy seam on and off, and a members read lists
exactly the hand-counted households. No skip: it runs wherever the unit suite runs.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_filters import _households
from .test_evaluate_metrics_handler import PG_ITEM, ROUTE, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.usefixtures("neptune"),
]

VIP = [f"h{n:02d}" for n in range(1, 7)]
NOT_VIP = [f"h{n:02d}" for n in range(7, 11)]


class _SQLite:
    """Runs each statement the handler sends on an in-process SQLite table of the ten households."""

    def __init__(self) -> None:
        self.db, self.calls = sqlite3.connect(":memory:"), []
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE households (household_id TEXT PRIMARY KEY, dma TEXT, vip BOOLEAN)")
        self.db.executemany("INSERT INTO households VALUES (?, 'X', ?)", [(h, h in VIP) for h in VIP + NOT_VIP])

    async def execute(self, sql: str, **_: Any) -> QueryResult:
        self.calls.append(sql)
        rows = [dict(r) for r in self.db.execute(sql).fetchall()]
        return QueryResult(rows=rows, columns=list(rows[0]) if rows else [], row_count=len(rows), truncated=False)


@pytest.fixture
def households() -> Iterator[_SQLite]:
    engine = _SQLite()
    try:
        yield engine
    finally:
        engine.db.close()


def _post(engine: _SQLite, call: dict[str, Any], seam: str) -> dict[str, Any]:
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.dict("os.environ", {"COA_SMITHY_FILTER_SEAM": seam}),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=engine),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        body: dict[str, Any] = json.loads(evaluate_metrics.handler(event, None)["body"])
    return body


FILTERS = [
    ({"dimension": "households.vip", "operator": "equals", "values": [True]}, VIP),
    ({"dimension": "households.vip", "operator": "equals", "values": [False]}, NOT_VIP),
    ({"dimension": "households.vip", "operator": "notEquals", "values": [True]}, NOT_VIP),
    ({"field": "households.vip", "op": "eq", "value": True}, VIP),
]
IDS = ["equals-true", "equals-false", "notEquals-true", "legacy-eq-true"]


@pytest.mark.parametrize("seam", ["off", "on"])
@pytest.mark.parametrize(("entry", "members"), FILTERS, ids=IDS)
def test_a_boolean_filter_count_is_the_hand_count(
    households: _SQLite, entry: dict[str, Any], members: list[str], seam: str
) -> None:
    _households()
    body = _post(households, {"entity": "household", "read": "count", "filters": [entry]}, seam)
    assert (body["status"], body.get("value"), body["answerExecutions"]) == ("ok", len(members), 1), body


@pytest.mark.parametrize("seam", ["off", "on"])
@pytest.mark.parametrize(("entry", "members"), FILTERS, ids=IDS)
def test_a_boolean_filter_members_read_lists_the_hand_counted_members(
    households: _SQLite, entry: dict[str, Any], members: list[str], seam: str
) -> None:
    _households()
    body = _post(households, {"entity": "household", "read": "members", "maxMembers": 20, "filters": [entry]}, seam)
    assert body["status"] == "ok", body
    assert sorted(m["value"] for m in body["members"]) == members
