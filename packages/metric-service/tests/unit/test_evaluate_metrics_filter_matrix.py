# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At the handler: every case of the one check-order matrix (coa_common.filter_conformance) through the handler.

A refused case is refused with the matrix's code and 0 executions before the tier1 seam; an "ok" case reaches it.
The body is sent as JSON text with each Decimal written as the number it is (100.00, NaN), as a client sends it.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.filter_conformance import DECLARED, all_cases
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_handler import CELLS, PG_ITEM, ROUTE, _Executor, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

CASES = all_cases()


def _declared(dataset: str) -> list[dict[str, Any]]:
    return [{"name": name.split(".")[1], **doc} for name, doc in DECLARED.items() if name.startswith(f"{dataset}.")]


def _matrix_namespace() -> None:
    """customers and orders with the matrix's governed fields, and revenue on orders."""
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    keys = {
        "customers": [{"name": "customer_id", "datatype": "string"}],
        "orders": [{"name": "order_id", "datatype": "string"}, {"name": "customer_id", "datatype": "string"}],
    }
    for dataset, primary in (("customers", "customer_id"), ("orders", "order_id")):
        source = {"dataSourceId": "S1", "table": dataset}
        fields = keys[dataset] + _declared(dataset)
        catalog.create_dataset("N1", {"name": dataset, "source": source, "primaryKey": [primary], "fields": fields})
    catalog.create_relationship(
        "N1",
        {
            "name": "orders_to_customers",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["customer_id"],
            "toColumns": ["customer_id"],
        },
    )
    identity = {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}
    catalog.create_entity("N1", {"name": "customer", "identity": identity})
    measure = {"agg": "SUM", "field": "orders.amount"}
    catalog.create_metric(
        "N1", {"name": "revenue", "dataset": "orders", "measure": measure, "allowedFilters": list(DECLARED)}, "P"
    )


def _text(call: dict[str, Any]) -> str:
    marked = json.dumps(call, default=lambda d: f"<decimal {d}>" if isinstance(d, Decimal) else d)
    return re.sub(r'"<decimal ([^>]*)>"', r"\1", marked)


def _post(call: dict[str, Any]) -> tuple[int, dict[str, Any], _Executor, list[Any]]:
    executor, seen = _Executor([CELLS]), []
    real = evaluate_metrics.evaluate_metrics

    async def spy(request: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(request)
        return await real(request, *args, **kwargs)

    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": _text(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
        patch.object(evaluate_metrics, "evaluate_metrics", spy),
    ):
        response = evaluate_metrics.handler(event, None)
    return response["statusCode"], json.loads(response["body"]), executor, seen


@pytest.mark.parametrize(("case", "rules", "filters", "expected"), CASES, ids=[c[0] for c in CASES])
def test_the_handler_agrees_with_the_matrix(case: str, rules: str, filters: list[Any], expected: str) -> None:
    _matrix_namespace()
    status, body, executor, seen = _post({"entity": "customer", "metrics": ["revenue"], "filters": filters})
    if expected == "ok":
        assert len(seen) == 1, (case, rules, body)
        return
    assert (status, body["status"], body.get("code"), body["answerExecutions"]) == (200, "refused", expected, 0), (
        case,
        rules,
        body,
    )
    assert executor.calls == [] and seen == []
