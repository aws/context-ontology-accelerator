# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Segment names are unique within a dataset and reusable by id, at their current revision (Queue V)."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.governed_catalog import measure_catalog
from coa_serve.tier1.metric_types import ComposeRefusal, MetricRead

pytestmark = pytest.mark.unit


def _catalog() -> tuple[Catalog, str, str]:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [{"name": "customer_id", "datatype": "string"}, {"name": "is_test", "datatype": "boolean"}],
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
                {"name": "customer_id", "datatype": "string"},
                {"name": "amount", "datatype": "decimal"},
                {"name": "status", "datatype": "string"},
            ],
        },
    )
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
    catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )
    on_customers = catalog.create_segment(
        "N1", {"name": "active", "scope": {"dataset": "customers"}, "body": {"sql": {"predicate": "is_test = FALSE"}}}
    )
    on_orders = catalog.create_segment(
        "N1", {"name": "active", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "status = 'completed'"}}}
    )
    return catalog, on_customers.segment_id, on_orders.segment_id


def test_two_datasets_each_define_active_and_a_repeat_in_one_dataset_is_refused() -> None:
    catalog, on_customers, on_orders = _catalog()
    assert on_customers != on_orders
    assert {catalog.get_segment("N1", s).scope.dataset for s in (on_customers, on_orders)} == {"customers", "orders"}
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_segment(
            "N1", {"name": "active", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "amount > 0"}}}
        )
    assert caught.value.code == refusals.DUPLICATE_NAME


def test_a_metric_filter_and_a_structured_call_resolve_each_active_by_id_at_its_current_revision() -> None:
    catalog, on_customers, on_orders = _catalog()
    revenue = catalog.create_metric(
        "N1",
        {
            "name": "revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "filters": [{"segment": on_orders}],
        },
        "P",
    )
    shipped = {"name": "active", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "status = 'shipped'"}}}
    catalog.update("N1", "segment", on_orders, shipped, 1, "P")
    assert catalog.revision("N1", "segment", on_orders) == 2
    assert catalog.get_metric("N1", revenue.metric_id).filters[0].segment_id == on_orders

    projected = measure_catalog(catalog, "N1")
    assert projected.metrics["revenue"].filters[0].segment == on_orders
    current = projected.segments[on_orders]
    assert (current.dataset, [f.value for f in current.filters]) == ("orders", ["shipped"])
    assert projected.segments[on_customers].dataset == "customers"
    assert "active" not in projected.segments  # a shared name is reachable by id only

    by_id = bind_metric_request(
        {"entity": "customer", "segments": [{"segment": on_customers}], "metrics": ["revenue"]}, projected
    )
    assert isinstance(by_id, MetricRead) and [s.segment for s in by_id.segments] == [on_customers]
    by_name = bind_metric_request(
        {"entity": "customer", "segments": [{"segment": "active"}], "metrics": ["revenue"]}, projected
    )
    assert isinstance(by_name, ComposeRefusal)
