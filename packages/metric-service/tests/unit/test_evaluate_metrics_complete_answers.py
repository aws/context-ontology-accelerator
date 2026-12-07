# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An EvaluateMetrics SQL answer is complete or refused, never silently partial.

A grouped read with more groups than the route allows is refused ``row_limit``: the executor's row cap must let the
compiled statement's one extra group through, or the overflow is cut off before it can be seen. A result the
executor reports as truncated is refused the same way, on the count read and the members read alike. A members read
with segment groups and no filters returns the members of its count read, groups included.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.sources import source_from_record
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_affinity_sql_demo import DATA_JSON, NAMESPACE, SOURCE, _above, _condition, _module, _SqliteAthena
from .test_evaluate_metrics_handler import ROUTE, _Sources
from .test_evaluate_metrics_operators_and_numbers import _handle
from .test_evaluate_metrics_qualified_question import _namespace
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

BY_CHANNEL = {"entity": "customer", "metrics": ["revenue"], "groupBy": [{"field": "orders.channel"}]}


def _group_rows(groups: int) -> list[dict[str, Any]]:
    total = {"is_total": 1, "group_key": None, "sum_value": Decimal(groups), "value_count": groups}
    total |= {"row_count": groups, "fact_count": groups}
    rows = [total]
    for index in range(groups):
        group = {"is_total": 0, "group_key": f"channel-{index:05d}", "sum_value": Decimal(1), "value_count": 1}
        rows.append(group | {"row_count": 1, "fact_count": 1})
    return rows


class _CappedEngine:
    """An engine that applies the statement's LIMIT, then the caller's row cap, and says when it cut rows off."""

    def __init__(self, rows: list[dict[str, Any]], *, truncated: bool | None = None) -> None:
        self.rows, self.truncated, self.max_rows = rows, truncated, []

    async def execute(self, sql: str, *, max_rows: int = 1000, **_: Any) -> QueryResult:
        self.max_rows.append(max_rows)
        limit = re.search(r"\bLIMIT\s+(\d+)\s*$", sql)
        rows = self.rows[: int(limit.group(1))] if limit else self.rows
        cut = len(rows) > max_rows
        rows = rows[:max_rows]
        truncated = cut if self.truncated is None else self.truncated
        return QueryResult(rows=rows, columns=list(rows[0]), row_count=len(rows), truncated=truncated)


def test_more_groups_than_the_route_allows_is_refused_not_cut_off() -> None:
    _namespace()
    engine = _CappedEngine(_group_rows(evaluate_metrics.MAX_GROUPS + 5))
    _, body, _ = _handle(BY_CHANNEL, executor=engine)
    assert (body["status"], body.get("code"), body["answerExecutions"]) == ("refused", "row_limit", 1), body


def test_exactly_the_allowed_groups_are_all_answered() -> None:
    _namespace()
    engine = _CappedEngine(_group_rows(evaluate_metrics.MAX_GROUPS))
    _, body, _ = _handle(BY_CHANNEL, executor=engine)
    assert (body["status"], len(body["groups"])) == ("ok", evaluate_metrics.MAX_GROUPS), body.get("code")


def test_a_result_the_executor_cut_off_is_refused() -> None:
    _namespace()
    engine = _CappedEngine(_group_rows(3), truncated=True)
    _, body, _ = _handle(BY_CHANNEL, executor=engine)
    assert (body["status"], body.get("code")) == ("refused", "row_limit"), body


GROUPED = {
    "segmentLogic": "AND",
    "segments": [_condition("app", "youtube", "0.8")],
    "segmentGroups": [
        {"logic": "OR", "segments": [_condition("genre", "sports", "0.5"), _condition("genre", "news", "0.5")]}
    ],
}


def _members(call: dict[str, Any], engine_type: type = _SqliteAthena, **engine_args: Any) -> tuple[dict[str, Any], Any]:
    module = _module()
    data = module.load_data(DATA_JSON)
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([NAMESPACE]), require_segment_semantics=True)
    catalog.register_source(NAMESPACE, source_from_record(SOURCE))
    report = import_namespace(catalog, NAMESPACE, module.catalog(data, SOURCE["sourceId"]), principal="test")
    assert not report.get("refused"), report
    engine = engine_type(module.tables(data), **engine_args)
    body = json.dumps({"entity": "household", "read": "members", "maxMembers": 40, **call})
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": NAMESPACE}, "body": body}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({SOURCE["sourceId"]: SOURCE})),
        patch.object(evaluate_metrics, "_query_executor", return_value=engine),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    assert response["statusCode"] == 200, response
    return json.loads(response["body"]), engine


def test_a_members_read_with_segment_groups_and_no_filters_keeps_its_groups() -> None:
    youtube = _above("app", "youtube", "0.8")
    expected = youtube & (_above("genre", "sports", "0.5") | _above("genre", "news", "0.5"))
    assert expected and expected != youtube, "the group narrows the cohort"
    body, engine = _members(GROUPED)
    assert (body["status"], len(engine.statements)) == ("ok", 1), body
    households = {m["value"].rsplit("/", 1)[-1] for m in body["members"]}
    assert households == expected, sorted(households ^ expected)


class _TruncatingAthena(_SqliteAthena):
    """The demo engine, reporting every result as cut off by its row cap."""

    async def execute(self, sql: str, **kwargs: Any) -> QueryResult:
        result = await super().execute(sql, **kwargs)
        return QueryResult(
            rows=result.rows,
            columns=result.columns,
            row_count=result.row_count,
            truncated=True,
            column_types=result.column_types,
        )


def test_a_members_result_the_executor_cut_off_is_refused() -> None:
    body, _ = _members({"segments": [_condition("app", "youtube", "0.8")]}, _TruncatingAthena)
    assert (body["status"], body.get("code")) == ("refused", "row_limit"), body
