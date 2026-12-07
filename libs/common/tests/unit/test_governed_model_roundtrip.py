# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export, then import into a fresh catalog: lossless, ids kept, principals from the importer."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import export_namespace, import_namespace
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

GOVERNANCE = {"businessOwner": "finance-analytics", "sla": {"freshness": "P1D", "support": "business-hours"}}


def _sources(catalog: Catalog) -> Catalog:
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    return catalog


def _populated() -> Catalog:
    catalog = _sources(Catalog(require_segment_semantics=False))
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
                {"name": "order_date", "datatype": "date", "dimension": {"isTime": True, "grains": ["DAY", "MONTH"]}},
            ],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [
                {"name": "customer_id", "datatype": "string"},
                {"name": "region", "datatype": "string", "dimension": True},
                {"name": "is_test", "datatype": "boolean"},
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
    entity = catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )
    segment = catalog.create_segment(
        "N1",
        {
            "name": "real",
            "scope": {"entityId": entity.entity_id},
            "parameters": [{"name": "t", "type": "number", "default": "0.30000000000000000001"}],
            "body": {"sql": {"predicate": "is_test = FALSE"}},
        },
    )
    catalog.create_metric(
        "N1",
        {
            "name": "net_revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "returnType": "decimal",
            "defaultTimeGrain": "MONTH",
            "timeDimension": "orders.order_date",
            "allowedDimensions": ["customers.region"],
            "filters": [{"segment": segment.segment_id}],
            "governance": GOVERNANCE,
        },
        principal="P",
    )
    return catalog


def test_export_import_is_lossless_and_keeps_ids() -> None:
    source = _populated()
    first = export_namespace(source, "N1")
    target = _sources(Catalog(require_segment_semantics=False))
    report = import_namespace(target, "N1", first, principal="R")
    assert report == {"imported": len(first["documents"]), "refused": []}
    second = export_namespace(target, "N1")
    assert second == first
    metric = target.metrics("N1")[0]
    assert (metric.default_time_grain, metric.return_type) == ("MONTH", "decimal")
    assert metric.governance.business_owner == "finance-analytics"
    assert (metric.defined_by, metric.updated_by) == ("R", "R")


def test_import_is_all_or_nothing() -> None:
    exported = export_namespace(_populated(), "N1")
    broken = {"documents": [d for d in exported["documents"] if d["kind"] != "relationship"], "loss": []}
    target = _sources(Catalog(require_segment_semantics=False))
    before = target.store_digest()
    with pytest.raises(refusals.ModelError) as caught:
        import_namespace(target, "N1", broken, principal="R")
    assert caught.value.code == refusals.UNREACHABLE_DIMENSION
    assert target.store_digest() == before


def test_import_refuses_an_export_with_losses() -> None:
    exported = export_namespace(_populated(), "N1")
    lossy = {**exported, "loss": [{"kind": "metric", "key": "X", "code": refusals.CORRUPT_RECORD}]}
    with pytest.raises(refusals.ModelError) as caught:
        import_namespace(_sources(Catalog(require_segment_semantics=False)), "N1", lossy, principal="R")
    assert caught.value.code == refusals.CORRUPT_RECORD
