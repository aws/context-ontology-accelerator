# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On the SQL route, ``maxMembers`` is bounded by the source.

The bound is the registered source's trusted ``max_rows`` (default 1000), not a fixed cap: above it the read is
``out_of_bounds`` with 0 answer executions, and a source whose ``max_rows`` is not admitted answers nothing.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_boundaries import _sql_catalog, _SqliteExecutor
from .test_evaluate_metrics_handler import PG_ITEM, ROUTE, _Sources
from .test_evaluate_metrics_language_neutral import BODIES
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


def _bare(body: dict[str, Any]) -> dict[str, Any]:
    """A refusal without its ``message`` (every refusal says why; these tests pin the code and the counters)."""
    return {k: v for k, v in body.items() if k != "message"}


def _source(**configuration: Any) -> dict[str, Any]:
    return {**PG_ITEM, "configuration": json.dumps({"engine": "postgresql", **configuration})}


def _members(bound: int, item: dict[str, Any]) -> tuple[dict[str, Any], _SqliteExecutor]:
    _sql_catalog()
    executor = _SqliteExecutor()
    call = {**BODIES["members"], "maxMembers": bound}
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": item})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    assert response["statusCode"] == 200
    return json.loads(response["body"]), executor


def test_above_the_source_bound_is_out_of_bounds_with_nothing_run() -> None:
    body, executor = _members(4, _source(maxRows=3))
    assert (_bare(body), executor.statements) == (
        {"status": "refused", "code": "out_of_bounds", "answerExecutions": 0},
        [],
    )


def test_at_the_source_bound_the_read_runs_once() -> None:
    body, executor = _members(3, _source(maxRows=3))
    assert body["answerExecutions"] == 1 and len(executor.statements) == 1, body


def test_a_source_bound_above_the_old_fixed_cap_is_honoured() -> None:
    body, executor = _members(1500, _source(maxRows=2000))
    assert (body["status"], len(executor.statements)) == ("ok", 1), body


@pytest.mark.parametrize(("bound", "status"), [(1000, "ok"), (1001, "refused")])
def test_without_a_declared_bound_the_default_is_1000(bound: int, status: str) -> None:
    assert _members(bound, _source())[0]["status"] == status


@pytest.mark.parametrize("rows", [True, "10", 0, 100001])
def test_a_source_whose_bound_is_not_admitted_answers_nothing(rows: Any) -> None:
    body, executor = _members(10, _source(maxRows=rows))
    assert (_bare(body), executor.statements) == (
        {"status": "refused", "code": "invalid_type", "answerExecutions": 0},
        [],
    )
