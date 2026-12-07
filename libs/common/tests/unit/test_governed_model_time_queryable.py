# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A grain request on a time field whose values carry no offset and no declared zone refuses."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.calls import plan_call
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Capabilities, Source

pytestmark = pytest.mark.unit

CAPS = Capabilities(("MEASURE",), ("SUM",), True, ("DAY", "MONTH"), 100)


def _catalog() -> tuple[Catalog, str]:
    catalog = Catalog()
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL", CAPS))
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "amount", "datatype": "decimal"},
                {"name": "status", "datatype": "string", "dimension": True},
                {"name": "bare", "datatype": "dateTime", "dimension": {"isTime": True}},
                {
                    "name": "local",
                    "datatype": "dateTime",
                    "dimension": {"isTime": True, "storedTimezone": "Europe/London"},
                },
            ],
        },
    )
    metric = catalog.create_metric(
        "N1", {"name": "total", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    return catalog, metric.metric_id


def _call(metric_id: str, field: str) -> dict:
    return {"read": "MEASURE", "metrics": [metric_id], "groupBy": [{"field": field, "grain": "DAY"}]}


def test_grain_on_offsetless_undeclared_zone_refuses() -> None:
    catalog, metric_id = _catalog()
    with pytest.raises(refusals.ModelError) as caught:
        plan_call(catalog, "N1", _call(metric_id, "orders.bare"))
    assert caught.value.code == refusals.SCHEMA_VALIDATION
    assert "time-queryable" in caught.value.message


def test_grain_on_a_non_time_field_refuses() -> None:
    catalog, metric_id = _catalog()
    with pytest.raises(refusals.ModelError) as caught:
        plan_call(catalog, "N1", _call(metric_id, "orders.status"))
    assert caught.value.code == refusals.SCHEMA_VALIDATION


def test_grain_on_a_declared_zone_field_is_planned() -> None:
    catalog, metric_id = _catalog()
    plan = plan_call(catalog, "N1", _call(metric_id, "orders.local"))
    assert "grain:DAY" in plan.required
