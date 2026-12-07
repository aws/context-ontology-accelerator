# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At the handler: every call of the one request-level matrix (coa_common.request_conformance) through it.

The governed namespace here is the matrix's CATALOG. A refused case gets the matrix's code with 0 executions before
the tier1 seam; a shape case may instead be the generated model's 400, which is the same level (step 1).
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_common.request_conformance import all_cases
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics

from .test_evaluate_metrics_segment_logic import _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

CASES = all_cases(serves_groups=evaluate_metrics.SQL_SERVES_SEGMENT_GROUPS)  # the SQL route's flag
SHAPE = {"undeclared_field", "invalid_shape", "not_in_enum", "invalid_type", "unsupported_feature", "out_of_bounds"}
GENERATED_400 = {
    "entity-not-a-name",
    "members-sample-limit-text",
    "order-by",
    "params-not-an-object",
    "segments-not-a-list",
}
"""Step-1 cases the strict generated model refuses before the shared validator can classify them."""


def _namespace() -> None:
    """The matrix's CATALOG as a governed namespace."""
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    customers = [
        {"name": "customer_id", "datatype": "string"},
        {"name": "credit", "datatype": "decimal"},
        {"name": "region", "datatype": "string", "dimension": True, "filterable": True},
    ]
    orders = [
        {"name": "order_id", "datatype": "string"},
        {"name": "customer_id", "datatype": "string"},
        {"name": "amount", "datatype": "decimal", "filterable": True},
        {"name": "secret", "datatype": "string"},
    ]
    for name, key, fields in (("customers", "customer_id", customers), ("orders", "order_id", orders)):
        source = {"dataSourceId": "S1", "table": name}
        catalog.create_dataset("N1", {"name": name, "source": source, "primaryKey": [key], "fields": fields})
    join = {"from": "orders", "to": "customers", "cardinality": "MANY_TO_ONE"}
    columns = {"fromColumns": ["customer_id"], "toColumns": ["customer_id"]}
    catalog.create_relationship("N1", {"name": "orders_to_customers", **join, **columns})
    identity = {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}
    catalog.create_entity("N1", {"name": "customer", "identity": identity, "dimensions": ["customers.region"]})
    segment = {
        "name": "credit_at_least",
        "scope": {"dataset": "customers"},
        "parameters": [{"name": "floor", "type": "number"}],
        "presets": {"low": {"floor": 1}, "high": {"floor": 9}},
        "body": {"sql": {"predicate": "credit >= :floor"}},
    }
    catalog.create_segment("N1", segment)
    metric = {
        "name": "revenue",
        "dataset": "orders",
        "measure": {"agg": "SUM", "field": "orders.amount"},
        "allowedDimensions": ["customers.region"],
        "allowedFilters": ["orders.amount"],
    }
    catalog.create_metric("N1", metric, "P")


@pytest.mark.parametrize(("case", "call", "expected"), CASES, ids=[c[0] for c in CASES])
def test_the_handler_agrees_with_the_request_matrix(case: str, call: dict[str, Any], expected: str) -> None:
    _namespace()
    status, body, executor, seen = _sql(call)
    if expected == "ok":
        assert len(seen) == 1 or len(executor.calls) == 1, (case, body)  # a members read runs without the spy
        return
    if status == 400:
        assert expected in SHAPE and case.split("+")[0] in GENERATED_400, (case, body)
        return
    assert (body["status"], body.get("code"), body["answerExecutions"], seen) == ("refused", expected, 0, []), case


def test_textual_member_sample_limit_is_rejected_by_the_rest_schema_without_execution() -> None:
    """REST rejects text first; direct shared-validator callers still receive invalid_type."""
    _, call, expected = next(entry for entry in CASES if entry[0] == "members-sample-limit-text")
    _namespace()

    status, body, executor, seen = _sql(call)

    assert expected == "invalid_type"
    assert (status, body["code"], body["path"], body["rule"]) == (
        400,
        "schema_validation",
        "/limit",
        "request.schema",
    )
    assert executor.calls == [] and seen == []
