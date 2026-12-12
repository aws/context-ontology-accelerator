# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A members read is served on the SQL route, through tier1's composer.

The call shape and its codes are the graph route's members read: ``maxMembers`` is required (``undeclared_field``),
an integer from 1 to the route's bound (``out_of_bounds``); metrics, groupBy and timeRange with members are
``unsupported_feature`` (filters are compiled by tier1: test_evaluate_metrics_sql_members_filters); a complete member
set larger than ``maxMembers`` is refused ``row_limit`` after its one execution, never truncated. Members carry
their identity kind (``SQL_KEY``), sorted.
A call the count read refuses is refused with the same code. The oracle is plain Python over the affinity data,
and every members answer has exactly as many members as the count read of the same call.
"""

from __future__ import annotations

import json
import random
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_control_plane_server.models.evaluate_metrics_response_content import EvaluateMetricsResponseContent
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.athena import AthenaTimeoutError
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_boundaries import DATA, ID, _sql_catalog, _SqliteExecutor
from .test_evaluate_metrics_handler import PG_ITEM, ROUTE, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

TARGETS = {kind: sorted({t for h in DATA.values() for t in h["scores"].get(kind, {})}) for kind in ("app", "brand")}
THRESHOLDS = ("0", "0.0", "0.35", "0.5", "0.8")
Condition = tuple[str, str, str, bool]  # kind, target, threshold, excluded


def _segment(kind: str, target: str, threshold: str, excluded: bool = False) -> dict[str, Any]:
    params = {kind: f"{ID}{kind}/{target}", "minScore": float(threshold)}
    return {"segment": f"{kind}Affinity", "params": params} | ({"polarity": "exclude"} if excluded else {})


def _call(conditions: list[Condition], logic: str = "and", **extra: Any) -> dict[str, Any]:
    segments = [_segment(*c) for c in conditions]
    return {"entity": "household", "segments": segments, "segmentLogic": logic.upper(), "read": "members", **extra}


def _expected(conditions: list[Condition], logic: str) -> list[str]:
    """Households in every (AND) or any (OR) condition: a score strictly above the threshold; NOT for an exclusion."""
    members = []
    for household, row in DATA.items():
        hits = []
        for kind, target, threshold, excluded in conditions:
            score = row["scores"].get(kind, {}).get(target)
            selected = score is not None and Decimal(score) > Decimal(threshold)
            hits.append(selected is not excluded)
        if all(hits) if logic == "and" else any(hits):
            members.append(f"{ID}hh/{household}")
    return sorted(members)


def _handle(call: dict[str, Any], executor: Any = None) -> tuple[dict[str, Any], Any]:
    executor = executor or _SqliteExecutor()
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    body = json.loads(response["body"])
    assert response["statusCode"] == 200, body
    EvaluateMetricsResponseContent.model_validate(body)
    return body, executor


def _refused(body: dict[str, Any], code: str, executions: int) -> None:
    assert (body["status"], body["code"], body["answerExecutions"]) == ("refused", code, executions), body


def test_a_members_read_is_served_on_the_sql_route() -> None:
    _sql_catalog()
    conditions = [("app", "youtube", "0.5", False)]
    body, executor = _handle(_call(conditions, maxMembers=100))
    assert (body["status"], body["answerExecutions"], len(executor.statements)) == ("ok", 1, 1), body
    assert body["members"] == [{"kind": "SQL_KEY", "value": m} for m in _expected(conditions, "and")]
    assert body["members"], "the fixture selects someone"
    assert body["query"].rstrip().endswith("LIMIT 101")
    assert executor.statements == [body["query"]]


def test_a_segment_is_found_by_its_id_as_by_its_name() -> None:
    """Segment is the segment id, or its name when no other segment shares it (Smithy)."""
    _sql_catalog()
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]))
    segment_id = next(s.segment_id for s in catalog.segments("N1") if s.name == "appAffinity")
    conditions = [("app", "youtube", "0.5", False)]
    by_name, _ = _handle(_call(conditions, maxMembers=100))
    by_id_call = _call(conditions, maxMembers=100)
    by_id_call["segments"][0]["segment"] = segment_id
    by_id, executor = _handle(by_id_call)
    assert (by_id["status"], by_id["members"], len(executor.statements)) == ("ok", by_name["members"], 1), by_id


def test_a_metric_over_another_dataset_filtering_by_the_segment_does_not_break_its_members_read() -> None:
    """A filtering metric's measure dataset is not joined into the segment's own compile; the members read is served."""
    _sql_catalog()
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=True)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    dmas = sorted({row["dma"] for row in DATA.values()})
    segment = catalog.create_segment(
        "N1",
        {
            "name": "inDma",
            "scope": {"dataset": "households"},
            "parameters": [{"name": "dma", "type": "enum", "allowedValues": dmas, "operator": "="}],
            "absence": "no_row_or_edge",
            "body": {"sqlText": "dma = :dma"},
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "household_id", "datatype": "string"},
                {"name": "amount", "datatype": "decimal"},
            ],
        },
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "orders_to_households",
            "from": "orders",
            "to": "households",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["household_id"],
            "toColumns": ["household_id"],
        },
    )
    catalog.create_metric(
        "N1",
        {
            "name": "dma_revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "filters": [{"segment": segment.segment_id, "values": {"dma": dmas[0]}}],
        },
        "P",
    )
    call = {"entity": "household", "segments": [{"segment": "inDma", "params": {"dma": dmas[0]}}], "read": "members"}
    body, _ = _handle({**call, "maxMembers": 1000})
    expected = sorted(f"{ID}hh/{h}" for h, row in DATA.items() if row["dma"] == dmas[0])
    assert (body["status"], [m["value"] for m in body["members"]]) == ("ok", expected), body
    assert expected, "the fixture selects someone"


def _random_conditions(rng: random.Random, logic: str) -> list[Condition]:
    conditions: list[Condition] = []
    for index in range(rng.randint(1, 8)):
        kind = rng.choice(("app", "brand"))
        excluded = logic == "and" and index > 0 and rng.random() < 0.3
        conditions.append((kind, rng.choice(TARGETS[kind]), rng.choice(THRESHOLDS), excluded))
    return conditions


@pytest.mark.parametrize("seed", range(40))
def test_members_match_the_oracle_and_the_count_read(seed: int) -> None:
    _sql_catalog()
    rng = random.Random(seed)
    logic = rng.choice(("and", "or"))
    conditions = _random_conditions(rng, logic)
    body, _ = _handle(_call(conditions, logic, maxMembers=1000))
    count, _ = _handle({**_call(conditions, logic), "read": "count"})
    expected = _expected(conditions, logic)
    assert [m["value"] for m in body["members"]] == expected, (conditions, logic)
    assert count["value"] == len(expected), count


def test_more_members_than_max_members_is_row_limit_after_one_execution() -> None:
    _sql_catalog()
    conditions = [("app", "youtube", "0", False)]
    size = len(_expected(conditions, "and"))
    assert size > 2
    body, executor = _handle(_call(conditions, maxMembers=size - 1))
    _refused(body, "row_limit", 1)
    assert len(executor.statements) == 1
    body, _ = _handle(_call(conditions, maxMembers=size))
    assert len(body["members"]) == size


def test_member_limit_returns_a_deterministic_sample_without_complete_cohort_refusal() -> None:
    _sql_catalog()
    conditions = [("app", "youtube", "0", False)]
    assert len(_expected(conditions, "and")) > 2

    body, executor = _handle(_call(conditions, maxMembers=2, limit=2))

    assert body["status"] == "ok"
    assert len(body["members"]) == 2
    assert len(executor.statements) == 1
    statement = executor.statements[0]
    assert "ORDER BY cohort." in statement
    assert statement.rstrip().endswith("LIMIT 2")


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        ({}, "undeclared_field"),
        ({"maxMembers": 0}, "out_of_bounds"),
        ({"maxMembers": 1001}, "out_of_bounds"),
        ({"maxMembers": 10, "limit": 0}, "out_of_bounds"),
        ({"maxMembers": 10, "limit": 11}, "out_of_bounds"),
        ({"maxMembers": 10, "metrics": ["member_count"]}, "unsupported_feature"),
        ({"maxMembers": 10, "groupBy": [{"field": "households.dma"}]}, "unsupported_feature"),
        ({"maxMembers": 10, "timeRange": {"start": "2026-01-01"}}, "unsupported_feature"),
    ],
    ids=[
        "no-max",
        "zero",
        "above-bound",
        "sample-zero",
        "sample-above-bound",
        "metrics",
        "group-by",
        "time-range",
    ],
)
def test_the_members_shape_refuses_as_the_graph_route_does(extra: dict[str, Any], code: str) -> None:
    _sql_catalog()
    body, executor = _handle(_call([("app", "youtube", "0.5", False)], **extra))
    _refused(body, code, 0)
    assert executor.statements == []


def test_a_members_read_needs_a_segment() -> None:
    _sql_catalog()
    body, _ = _handle({"entity": "household", "segments": [], "read": "members", "maxMembers": 10})
    _refused(body, "unsupported_composition", 0)


@pytest.mark.parametrize(
    ("segment", "code"),
    [({"segment": "noSuchSegment"}, "unknown_metric"), ({**_segment("app", "youtube", "0.5"), "params": {}}, None)],
    ids=["unknown-segment", "unbound-parameter"],
)
def test_a_call_the_count_read_refuses_is_refused_with_the_same_code(segment: dict[str, Any], code: str | None) -> None:
    _sql_catalog()
    call = {"entity": "household", "segments": [segment], "read": "members", "maxMembers": 10}
    count, _ = _handle({"entity": "household", "segments": [segment], "read": "count"})
    expected = code or count["code"]
    body, executor = _handle(call)
    _refused(body, expected, 0)
    assert count["status"] == "refused" and count["code"] == expected and executor.statements == []


class _Raising:
    def __init__(self, error: BaseException) -> None:
        self.error, self.statements = error, []

    async def execute(self, sql: str, **_: Any) -> Any:
        self.statements.append(sql)
        raise self.error


@pytest.mark.parametrize(
    ("error", "code", "cancellation"),
    [
        (AthenaTimeoutError("Athena query q FAILED: Query timed out", remote_cancelled=True), "timeout", "observed"),
        (TimeoutError(), "timeout", "unproven"),
        (RuntimeError("engine"), "engine_error", None),
    ],
    ids=["engine-limit", "deadline", "engine-error"],
)
def test_an_execution_failure_is_typed_as_on_the_count_read(
    error: BaseException, code: str, cancellation: str | None
) -> None:
    _sql_catalog()
    body, executor = _handle(_call([("app", "youtube", "0.5", False)], maxMembers=10), _Raising(error))
    _refused(body, code, 1)
    assert body.get("remoteCancellation") == cancellation and len(executor.statements) == 1
