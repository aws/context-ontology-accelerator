# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SPARQL sources declare MEASURE and the SQL aggregates.

T1/T2: the exact defaults (sparql widened, SQL unchanged). T3: a governed metric over a graph fact dataset passes
the capability gate for every aggregate. T4: what neither language declares (groupBy, time grains) is still
refused, naming exactly that.
"""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.calls import evaluate
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

S = "https://example.test/shop/schema/"
AGGREGATES = ("COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX")


def _graph_catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "G1", "graphClass": S + "Customer"},
            "primaryKey": ["customer"],
            "fields": [{"name": "customer", "datatype": "iri"}],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "G1", "graphClass": S + "Order"},
            "primaryKey": ["order"],
            "fields": [
                {"name": "order", "datatype": "iri"},
                {"name": "amount", "datatype": "decimal", "expr": {"predicate": S + "amount"}, "scale": 2},
                {"name": "status", "datatype": "string", "expr": {"predicate": S + "status"}, "dimension": True},
            ],
        },
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "placed_by",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "graph": {"predicate": S + "placed", "direction": "OBJECT_TO_SUBJECT"},
        },
    )
    return catalog


@pytest.mark.parametrize(
    ("register_source_arg", "case_register_source_arg", "case_register_source_arg_2", "case_caps"),
    [
        pytest.param("G1", "sparql", "1.1", "G1", id="t1_the_sparql_default_declares_measure_and_the_six_aggregates"),
        pytest.param("S1", "sql", "TRINO", "S1", id="t2_the_sql_default_is_unchanged"),
    ],
)
def test_register_source(register_source_arg, case_register_source_arg, case_register_source_arg_2, case_caps) -> None:
    catalog = Catalog()
    catalog.register_source("N1", Source(register_source_arg, case_register_source_arg, case_register_source_arg_2))
    caps = catalog.capabilities("N1", case_caps)
    assert (caps.reads, caps.aggregates, caps.group_by, caps.time_grains, caps.max_rows) == (
        ("MEMBERS", "COUNT", "MEASURE"),
        AGGREGATES,
        False,
        (),
        10000,
    )


@pytest.mark.parametrize("agg", AGGREGATES)
def test_a_graph_metric_passes_the_gate_for_every_aggregate(agg: str) -> None:
    catalog = _graph_catalog()
    metric = catalog.create_metric(
        "N1", {"name": f"m_{agg.lower()}", "dataset": "orders", "measure": {"agg": agg, "field": "orders.amount"}}, "P"
    )
    plans: list[object] = []
    evaluate(catalog, "N1", {"read": "MEASURE", "metrics": [metric.metric_id]}, plans.append)
    (plan,) = plans
    assert plan.required == ("read:MEASURE", f"aggregate:{agg}")  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("group_by", "missing"),
    [([{"field": "orders.status"}], "['groupBy']"), ([{"field": "orders.status", "grain": "DAY"}], "['groupBy', ")],
)
def test_what_neither_language_declares_is_still_refused(group_by: list[dict[str, str]], missing: str) -> None:
    catalog = _graph_catalog()
    metric = catalog.create_metric(
        "N1", {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    plans: list[object] = []
    with pytest.raises(refusals.ModelError) as caught:
        evaluate(catalog, "N1", {"read": "MEASURE", "metrics": [metric.metric_id], "groupBy": group_by}, plans.append)
    assert caught.value.code == refusals.UNSUPPORTED_CAPABILITY and missing in caught.value.message
    assert "read:MEASURE" not in caught.value.message and "aggregate:" not in caught.value.message
    assert plans == []
