# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reach at the handler: the opt-in reach matrix through EvaluateMetrics, on a governed namespace.

The matrix namespace plus pageviews (no relationship), returns (two relationships to customers) and tickets, whose
relationship to customers its registration probe demoted (the governed store refuses ONE_TO_MANY outright,
so a demoted relationship is how a non-many-to-one path is stored). Each case gets its code with 0 executions.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common import request_conformance as rc
from coa_common.governed_model.catalog import Catalog, ProbeResult
from coa_common.governed_model.sources import Source
from coa_metrics import governed_store

from .test_evaluate_metrics_request_matrix import _namespace
from .test_evaluate_metrics_segment_logic import _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

CASES = rc.reach_cases()


def _demote_tickets(catalog: Catalog, namespace: str, relationship: Any) -> ProbeResult:
    return ProbeResult(demoted=relationship.name == "tickets_from_customers")


def _reach_namespace() -> None:
    _namespace()
    catalog = Catalog(
        store=governed_store.NeptuneEnvelopeStore(["N1"]),
        require_segment_semantics=False,
        relationship_probe=_demote_tickets,
    )
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    for name in ("pageviews", "returns", "tickets"):
        source = {"dataSourceId": "S1", "table": name}
        fields = [{"name": "customer_id", "datatype": "string"}, {"name": "amount", "datatype": "decimal"}]
        catalog.create_dataset("N1", {"name": name, "source": source, "primaryKey": ["customer_id"], "fields": fields})
    columns = {"fromColumns": ["customer_id"], "toColumns": ["customer_id"], "cardinality": "MANY_TO_ONE"}
    for name, dataset in (
        ("returns_to_customers", "returns"),
        ("returns_by_agent", "returns"),
        ("tickets_from_customers", "tickets"),
    ):
        catalog.create_relationship("N1", {"name": name, "from": dataset, "to": "customers", **columns})
    for name, dataset in (("visits", "pageviews"), ("refunds", "returns"), ("ticket_hours", "tickets")):
        catalog.create_metric(
            "N1", {"name": name, "dataset": dataset, "measure": {"agg": "SUM", "field": f"{dataset}.amount"}}, "P"
        )


@pytest.mark.parametrize(("case", "call", "expected"), CASES, ids=[c[0] for c in CASES])
def test_the_handler_refuses_reach_at_step_2(case: str, call: dict[str, Any], expected: str) -> None:
    _reach_namespace()
    status, body, executor, seen = _sql(call)
    assert (status, body["status"], body.get("code"), body["answerExecutions"], seen) == (
        200,
        "refused",
        expected,
        0,
        [],
    ), (case, body)
