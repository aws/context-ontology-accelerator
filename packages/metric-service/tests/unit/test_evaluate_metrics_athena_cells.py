# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Athena's string cells are typed from the result-set metadata before the seam.

Athena returns every cell as its ``VarCharValue`` string and reports each column's engine type in
``QueryResult.column_types``. The handler types the cells by that metadata, never by what a string looks
like, so counts and measures decode exactly; a column without a known type fails closed.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.evaluate_metrics_response_content import EvaluateMetricsResponseContent
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_handler import CALL, PG_ITEM, ROUTE, SUM_REVENUE_SQL, _governed, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

ATHENA_CELLS = {"sum_value": "180.00", "value_count": "3", "row_count": "4", "fact_count": "4"}
ATHENA_TYPES = {"sum_value": "decimal(18,2)", "value_count": "bigint", "row_count": "bigint", "fact_count": "bigint"}


class _Athena:
    """An Athena-shaped result: every cell a string, the engine types in ``column_types``."""

    def __init__(self, types: dict[str, str]) -> None:
        self.types, self.calls = types, 0

    async def execute(self, sql: str, **_: Any) -> QueryResult:
        self.calls += 1
        return QueryResult(
            rows=[dict(ATHENA_CELLS)],
            columns=list(ATHENA_CELLS),
            row_count=1,
            truncated=False,
            engine="athena",
            column_types=self.types,
        )


def _call(executor: _Athena) -> dict[str, Any]:
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(CALL)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        body: dict[str, Any] = json.loads(evaluate_metrics.handler(event, None)["body"])
    EvaluateMetricsResponseContent.model_validate(body)
    return body


def test_athena_string_cells_decode_exactly_through_their_column_types() -> None:
    _governed()
    executor = _Athena(ATHENA_TYPES)
    assert _call(executor) == {
        "status": "ok",
        "value": "180.00",
        "answerExecutions": 1,
        "columns": [{"name": "revenue", "role": "measure", "datatype": "decimal"}],
        "rows": [["180.00"]],
        "query": SUM_REVENUE_SQL,
    }
    assert executor.calls == 1


@pytest.mark.parametrize(
    "types", [{**ATHENA_TYPES, "row_count": "map(varchar,bigint)"}, {"sum_value": "decimal(18,2)"}]
)
def test_a_column_without_a_known_type_fails_closed(types: dict[str, str]) -> None:
    _governed()
    body = _call(_Athena(types))
    assert (body["status"], body["code"], body["answerExecutions"]) == ("refused", "engine_error", 1)
