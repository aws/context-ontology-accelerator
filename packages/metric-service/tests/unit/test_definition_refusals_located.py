# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On SQL, a refused SQL segment (fragment) or metric save says what, where, why.

Every 400 of CreateMetric and UpdateMetric for a refused definition carries, beside the unchanged ``message``, the
typed ``code``, the RFC 6901 JSON pointer ``path`` of the offending element in the request body, and the ``rule``
id of the grammar or admission rule that failed. The cases are those of a create-metric probe that refused each one.
"""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import create_metric, evaluate_metrics, update_metric
from coa_metrics.neptune_client import MetricDefinition, MetricDialect

from .test_evaluate_metrics_handler import ROUTE

os.environ.setdefault("ALLOWED_ORIGIN", "https://test.example.com")

pytestmark = pytest.mark.unit

FRAGMENT_METRIC: dict[str, Any] = {
    "name": "affinity_to",
    "description": "d",
    "dataSourceId": "ds-abc123",
    "sourceTable": "members",
    "fragment": {
        "memberKey": "m.id",
        "joins": [
            {
                "table": "affinities",
                "alias": "a",
                "on": [{"left": "a.member_id", "right": "m.id"}],
                "relationship": "ONE_TO_MANY",
            }
        ],
        "filters": [{"column": "a.topic_id", "op": "EQ", "param": "topic"}],
        "parameters": [{"name": "topic", "type": "ENTITY"}],
        "dimensions": {"region": "m.region"},
    },
}
EXPRESSION_METRIC: dict[str, Any] = {
    "name": "revenue",
    "description": "d",
    "dataSourceId": "ds-abc123",
    "sourceTable": "orders",
    "expression": {"dialects": [{"dialect": "TRINO", "expression": "SUM(amount)"}]},
}
Mutate = Callable[[dict[str, Any]], Any]
CASES: list[tuple[str, dict[str, Any], Mutate, tuple[str, str, str]]] = [
    (
        "undeclared-param",
        FRAGMENT_METRIC,
        lambda b: b["fragment"].update(filters=[{"column": "a.topic_id", "op": "EQ", "param": "ghost"}]),
        ("schema_validation", "/fragment/filters/0/param", "fragment.filter.param-declared"),
    ),
    (
        "bounds-unordered",
        FRAGMENT_METRIC,
        lambda b: b["fragment"]["parameters"].append({"name": "t", "type": "NUMBER", "minimum": 5, "maximum": 1}),
        ("schema_validation", "/fragment/parameters/1/minimum", "fragment.parameter.bounds-ordered"),
    ),
    (
        "bad-identifier",
        FRAGMENT_METRIC,
        lambda b: b["fragment"].update(measures=[{"name": "n FROM secret --", "agg": "COUNT"}]),
        ("schema_validation", "/fragment/measures/0/name", "fragment.identifier"),
    ),
    (
        "missing-member-key",
        FRAGMENT_METRIC,
        lambda b: b["fragment"].pop("memberKey"),
        ("schema_validation", "/fragment/memberKey", "request.schema"),
    ),
    (
        "union-typed-scalar",
        FRAGMENT_METRIC,
        lambda b: b["fragment"]["parameters"].append({"name": "t", "type": "NUMBER", "minimum": "abc"}),
        ("schema_validation", "/fragment/parameters/1/minimum", "request.schema"),
    ),
    (
        "dimension-join-named-joins",
        FRAGMENT_METRIC,
        lambda b: b["fragment"].update(
            dimensionJoins={"joins": {"table": "t;--", "alias": "d", "on": [{"left": "d.id", "right": "m.id"}]}}
        ),
        ("schema_validation", "/fragment/dimensionJoins/joins/table", "fragment.identifier"),
    ),
    (
        "dml",
        EXPRESSION_METRIC,
        lambda b: b["expression"]["dialects"][0].update(expression="DELETE FROM orders"),
        ("unsupported_syntax", "/expression/dialects/0/expression", "metric.expression.read-only"),
    ),
    (
        "bad-dialect",
        EXPRESSION_METRIC,
        lambda b: b["expression"]["dialects"][0].update(dialect="ATHENA"),
        ("not_in_enum", "/expression/dialects/0/dialect", "request.schema"),
    ),
    (  # a body with both is saved as its fragment, with expression_ignored (test_fragment_metric_expression.py)
        "no-body",
        EXPRESSION_METRIC,
        lambda b: b.pop("expression"),
        ("schema_validation", "", "metric.body-shape"),
    ),
]


def _create(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event = {
        "pathParameters": {"namespaceId": "ns"},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "u"}},
    }
    with (
        patch("coa_metrics.api.create_metric._get_neptune") as neptune,
        patch("coa_metrics.api.create_metric._enforce_source", return_value=(None, None)),
    ):
        neptune.return_value.get_metric.return_value = None
        response = create_metric.handler(event, None)
    return response["statusCode"], json.loads(response["body"])


# The stored metric an update replaces: a raw SQL metric, so the refusal is the body's own.
STORED_SQL_METRIC = MetricDefinition(
    name="stored",
    description="stored",
    expression_dialects=[MetricDialect("TRINO", "SELECT COUNT(*) FROM orders")],
    data_source_id="ds",
    source_table="orders",
)


def _update(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    path = {"namespaceId": "ns", "name": body["name"]}
    event = {"pathParameters": path, "body": json.dumps(body), "requestContext": {"authorizer": {"principalId": "u"}}}
    with (
        patch("coa_metrics.api.update_metric._get_neptune") as neptune,
        patch("coa_metrics.api.update_metric._enforce_source", return_value=(None, None)),
    ):
        neptune.return_value.get_metric.return_value = STORED_SQL_METRIC
        response = update_metric.handler(event, None)
    return response["statusCode"], json.loads(response["body"])


@pytest.mark.parametrize("save", [_create, _update], ids=["create", "update"])
@pytest.mark.parametrize(("name", "base", "mutate", "expected"), CASES, ids=[c[0] for c in CASES])
def test_a_refused_save_names_its_code_path_and_rule(
    save: Callable[[dict[str, Any]], tuple[int, dict[str, Any]]],
    name: str,
    base: dict[str, Any],
    mutate: Mutate,
    expected: tuple[str, str, str],
) -> None:
    body = copy.deepcopy(base)
    mutate(body)
    status, answer = save(body)
    assert status == 400 and answer.get("message"), answer
    assert (answer.get("code"), answer.get("path"), answer.get("rule")) == expected, answer


def _resolve(body: Any, path: str, *, missing_last: bool) -> bool:
    """Every token of ``path`` names a node of ``body``; with ``missing_last``, the last names an absent member."""
    tokens = [t.replace("~1", "/").replace("~0", "~") for t in path.split("/")[1:]]
    node = body
    for i, token in enumerate(tokens):
        last = i == len(tokens) - 1
        if isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        elif isinstance(node, dict) and token in node:
            node = node[token]
        else:
            return last and missing_last and isinstance(node, dict)
    return not missing_last


def test_the_path_check_fails_on_a_path_outside_the_request() -> None:
    body = {"fragment": {"parameters": [{"minimum": "abc"}]}}
    assert _resolve(body, "/fragment/parameters/0/minimum", missing_last=False)
    assert not _resolve(body, "/fragment/parameters/0/minimum/float", missing_last=False)
    assert not _resolve(body, "/fragment/nosuch/9", missing_last=False)
    assert not _resolve(body, "/fragment/parameters/1", missing_last=False)
    assert _resolve(body, "/fragment/memberKey", missing_last=True)


def test_each_path_points_at_an_element_of_the_request() -> None:
    for name, base, mutate, (_, path, _) in CASES:
        body = copy.deepcopy(base)
        mutate(body)
        assert _resolve(body, path, missing_last=name.startswith("missing-")), (name, path)


def test_an_evaluate_schema_error_on_a_union_typed_field_points_at_the_field() -> None:
    """Pydantic's union branch tag (``/timeoutMs/float``) is not a node of the body."""
    body = {"entity": "user", "metrics": ["member_count"], "timeoutMs": "x"}
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(body)}
    answer = json.loads(evaluate_metrics.handler(event, None)["body"])
    assert (answer.get("code"), answer.get("path")) == ("schema_validation", "/timeoutMs"), answer


def _saved_with_both(module: Any, stored: MetricDefinition | None) -> tuple[int, dict[str, Any], MetricDefinition]:
    """A body with the fragment and an expression beside it, saved: (status, answer, the metric written)."""
    body = {**copy.deepcopy(EXPRESSION_METRIC), "fragment": copy.deepcopy(FRAGMENT_METRIC["fragment"])}
    path = {"namespaceId": "ns", **({"name": body["name"]} if stored is not None else {})}
    event = {"pathParameters": path, "body": json.dumps(body), "requestContext": {"authorizer": {"principalId": "u"}}}
    name = module.__name__.rsplit(".", 1)[1]
    with (
        patch(f"coa_metrics.api.{name}._get_neptune") as neptune,
        patch(f"coa_metrics.api.{name}._enforce_source", return_value=(None, None)),
        patch(f"coa_metrics.api.{name}._get_opensearch"),
        patch(f"coa_metrics.api.{name}._get_eventbridge"),
    ):
        neptune.return_value.get_metric.return_value = stored
        response = module.handler(event, None)
        writer = neptune.return_value.update_metric if stored is not None else neptune.return_value.create_metric
        written = writer.call_args[0][-1] if writer.called else None
    return response["statusCode"], json.loads(response["body"]), written


@pytest.mark.parametrize(
    ("module", "stored", "status"),
    [(create_metric, None, 201), (update_metric, STORED_SQL_METRIC, 200)],
    ids=["create", "update"],
)
def test_a_body_with_both_saves_its_fragment_and_names_the_ignored_expression(
    module: Any, stored: MetricDefinition | None, status: int
) -> None:
    """When a body carries a fragment, the fragment wins: the expression beside it is not stored, and named."""
    saved_status, answer, written = _saved_with_both(module, stored)
    assert saved_status == status, answer
    assert [w["field"] for w in answer.get("warnings", []) if w["field"] == "expression_ignored"] == [
        "expression_ignored"
    ]
    assert written is not None and written.expression_dialects == []
    assert written.fragment is not None and written.fragment.member_key == FRAGMENT_METRIC["fragment"]["memberKey"]
