# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An author's metric over a table never runs, or shows its SQL, for a caller whose table grant excludes it.

The analyst's metric grant names the metrics and it has ``viewSource``; its table or column grant leaves out
``hr.salaries``, and that decides what runs and what is shown.
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics.api import delete_metric
from coa_metrics.neptune_client import MetricDefinition, MetricDialect, MetricNeptuneClient

from . import golden_compat as gc
from . import h2_recorder as h2
from .test_metric_authorization_matrix import BLIND, CALLERS, FULL, LISTINGS, ORDER, _send

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

SOURCE = gc.SQL_SOURCE["sourceId"]
SALARIES = {
    "name": "salaries",
    "source": {"dataSourceId": SOURCE, "table": "hr.salaries"},
    "primaryKey": ["staff_id"],
    "fields": [{"name": "staff_id", "datatype": "string"}, {"name": "salary", "datatype": "decimal", "scale": 2}],
}
STAFF = {"name": "staff", "identity": {"kind": "SQL_KEY", "dataset": "salaries", "key": ["staff_id"]}}
PEOPLE_COST = {"name": "people_cost", "dataset": "salaries", "measure": {"agg": "SUM", "field": "salaries.salary"}}
HEAD_COST = MetricDefinition(
    name="head_cost",
    description="Total pay",
    expression_dialects=[MetricDialect(dialect="TRINO", expression="SELECT SUM(salary) FROM hr.salaries")],
    data_source_id=SOURCE,
    source_table="hr.salaries",
    effective_from="2026-11-01",
    defined_by="steward@example.com",
)
NAMED = ["people_cost", "head_cost", "revenue", "total_revenue"]
RESTRICTIONS = {
    "table-not-allowed": {"tableAllowlist": ["sales.orders", "public.orders"]},
    "column-denied": {"columnDenylist": {"hr.salaries": ["salary"], "salaries": ["salary"]}},
}
HR_TEXT = ("hr.salaries", "salary", "SELECT")
EVALUATE_PEOPLE = {"entity": "staff", "metrics": ["people_cost"]}
EVALUATE_REVENUE = {"entity": "order", "metrics": ["revenue"]}
CALLS = {
    "evaluate": ("POST", h2.EVALUATE, {"body": EVALUATE_PEOPLE}),
    "compile": ("POST", h2.EVALUATE + "/compile", {"body": EVALUATE_PEOPLE}),
    "get": ("GET", h2.METRIC, {"name": "head_cost"}),
    "get-model": ("GET", h2.METRIC, {"name": "head_cost", "query": {"view": "models"}}),
    "get-model-governed": ("GET", h2.METRIC, {"name": "people_cost", "query": {"view": "models"}}),
    **{name: ("GET", resource, {"query": query}) for name, (resource, query, _) in LISTINGS.items()},
}


@pytest.fixture(autouse=True)
def world() -> Iterator[None]:
    quiet = {"_get_opensearch": MagicMock(), "_get_eventbridge": MagicMock()}
    with h2.built("sql-metrics-mixed"), patch.multiple(delete_metric, **quiet):
        documents = [("entity", ORDER), ("dataset", SALARIES), ("entity", STAFF), ("metric", PEOPLE_COST)]
        gc._load(gc.SQL_SOURCE, [{"kind": kind, "key": doc["name"], "document": doc} for kind, doc in documents])
        MetricNeptuneClient().create_metric(h2.NS, HEAD_COST)
        yield


@pytest.fixture(params=list(RESTRICTIONS), ids=list(RESTRICTIONS))
def analyst(request: pytest.FixtureRequest) -> Iterator[str]:
    row = {"role": "data-analyst", "allowedMetrics": NAMED, **RESTRICTIONS[request.param]}
    authorizer = {"sub": "deputy", "email": "deputy@example.com", **FULL}
    with patch.dict(CALLERS, {"deputy": (authorizer, row)}):
        yield "deputy"


def test_the_author_s_metrics_run_and_show_for_the_author() -> None:
    evaluated = _send("steward", "POST", h2.EVALUATE, body=EVALUATE_PEOPLE)
    assert evaluated.status == 200 and len(evaluated.statements) == 1, evaluated.body
    compiled = _send("steward", "POST", h2.EVALUATE + "/compile", body=EVALUATE_PEOPLE)
    assert compiled.body["status"] == "ok" and "hr.salaries" in compiled.body["query"]
    assert "hr.salaries" in _send("steward", "GET", h2.METRIC, name="head_cost").response["body"]


@pytest.mark.parametrize("route", ["evaluate", "compile"])
def test_evaluate_and_compile_refuse_before_anything_runs_and_show_no_statement(analyst: str, route: str) -> None:
    method, resource, request = CALLS[route]
    answer = _send(analyst, method, resource, **request)
    assert answer.status == 200 and answer.body["status"] == "refused", answer.body
    assert answer.body["code"] == "guard_denied", answer.body
    assert answer.statements == [] and "query" not in answer.body
    assert not [text for text in HR_TEXT if text in answer.response["body"]], answer.body


@pytest.mark.parametrize("route", [name for name in CALLS if name not in {"evaluate", "compile"}])
def test_every_read_withholds_the_definition_over_the_restricted_table(
    analyst: str, route: str, request: pytest.FixtureRequest
) -> None:
    method, resource, call = CALLS[route]
    shown = HR_TEXT if route.startswith("get") else HR_TEXT[:2]  # listings hold other metrics' SQL too
    if route == "catalog" and request.node.callspec.params["analyst"] == "column-denied":
        # The catalog lists the datasets Tier 1 composes over, so a table the caller may read is named; the denied
        # column and its expression are not (a table it may not read is held to the full text above).
        shown = HR_TEXT[1:2]
    author = _send("steward", method, resource, **call)
    assert any(text in author.response["body"] for text in shown), (route, author.body)
    answer = _send(analyst, method, resource, **call)
    assert answer.status == 200, answer.response
    if route != "catalog":  # the evaluate catalog leaves out what it cannot evaluate for the caller
        assert "head_cost" in answer.response["body"] or "people_cost" in answer.response["body"], route
    assert not [text for text in shown if text in answer.response["body"]], (route, answer.body)


def test_the_restriction_still_lets_metrics_over_allowed_tables_run(analyst: str) -> None:
    answer = _send(analyst, "POST", h2.EVALUATE, body=EVALUATE_REVENUE)
    assert answer.status == 200 and len(answer.statements) == 1, answer.body


def test_a_schema_blind_caller_s_compile_answers_without_sql() -> None:
    authorizer = {"sub": "blind", "email": "blind@example.com", **BLIND}
    with patch.dict(CALLERS, {"blind": (authorizer, {"role": "data-analyst"})}):
        for body in (EVALUATE_PEOPLE, EVALUATE_REVENUE):
            answer = _send("blind", "POST", h2.EVALUATE + "/compile", body=body)
            assert answer.body["status"] == "ok" and "query" not in answer.body, answer.body
            assert "SELECT" not in answer.response["body"] and answer.statements == []
