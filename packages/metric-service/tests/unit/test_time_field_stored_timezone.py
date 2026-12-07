# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""StoredTimezone reads back from storage; an undeclared offset-less field refuses range and grain."""

from __future__ import annotations

import json

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_serve.tier1.governed_catalog import measure_catalog
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import ComposeRefusal, MetricRead, RefusalReason, TimeRange

pytestmark = pytest.mark.unit


def _catalog(stored: str | None) -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    dimension: dict[str, object] = {"isTime": True, "grains": ["DAY", "MONTH"]}
    if stored is not None:
        dimension["storedTimezone"] = stored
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
                {"name": "order_date_local", "datatype": "dateTime", "dimension": dimension},
            ],
        },
    )
    catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["customer_id"]}}
    )
    catalog.create_metric(
        "N1",
        {
            "name": "revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "timeDimension": "orders.order_date_local",
            "timezone": "Europe/London",
        },
        "P",
    )
    return catalog


def test_time_field_stored_timezone_declaration_end_to_end() -> None:
    declared = _catalog("Europe/London")
    raw = json.loads(declared.raw("N1", "dataset", "orders"))["document"]
    field = next(f for f in raw["fields"] if f["name"] == "order_date_local")
    print("STORED", field)
    assert field["dimension"]["storedTimezone"] == "Europe/London"
    with pytest.raises(refusals.ModelError) as caught:
        _catalog("BST")
    assert (caught.value.code, "BST" in caught.value.message) == ("schema_validation", True), caught.value
    bare = measure_catalog(_catalog(None), "N1")
    ranged = compile_read(MetricRead("customer", "revenue", time_range=TimeRange("2026-04-01", "2026-05-01")), bare)
    grained = compile_read(
        MetricRead("customer", "revenue", group_by="orders.order_date_local", group_grain="DAY"), bare
    )
    print("BARE", ranged, grained)
    assert isinstance(ranged, ComposeRefusal) and ranged.reason is RefusalReason.TIME_NOT_QUERYABLE
    assert isinstance(grained, ComposeRefusal) and grained.reason is RefusalReason.TIME_NOT_QUERYABLE
    london = compile_read(
        MetricRead("customer", "revenue", time_range=TimeRange("2026-04-01", "2026-05-01")),
        measure_catalog(declared, "N1"),
    )
    print("LONDON", london.sql if isinstance(london, CompiledRead) else london)
    assert isinstance(london, CompiledRead)
