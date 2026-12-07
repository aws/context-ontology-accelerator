# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The governed model's interface for the SQL aggregate compiler: filterable fields, scales, metric grain, relationship
probes."""

from __future__ import annotations

import copy

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog, ProbeResult
from coa_common.governed_model.datasets import encode_dataset
from coa_common.governed_model.metrics import encode_metric
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

ORDERS = {
    "name": "orders",
    "source": {"dataSourceId": "S1", "table": "orders"},
    "primaryKey": ["order_id"],
    "fields": [
        {"name": "order_id", "datatype": "string"},
        {"name": "customer_id", "datatype": "string"},
        {"name": "amount", "datatype": "decimal", "scale": 2},
        {"name": "status", "datatype": "string", "dimension": True, "filterable": True},
    ],
}
CUSTOMERS = {
    "name": "customers",
    "source": {"dataSourceId": "S1", "table": "customers"},
    "primaryKey": ["customer_id"],
    "fields": [{"name": "customer_id", "datatype": "string"}],
}
REL = {
    "name": "orders_to_customers",
    "from": "orders",
    "to": "customers",
    "cardinality": "MANY_TO_ONE",
    "fromColumns": ["customer_id"],
    "toColumns": ["customer_id"],
}


def _catalog(probe: object = None) -> Catalog:
    catalog = Catalog(relationship_probe=probe) if probe is not None else Catalog()
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset("N1", ORDERS)
    catalog.create_dataset("N1", CUSTOMERS)
    return catalog


def _field(name: str, **extra: object) -> dict:
    doc = copy.deepcopy(ORDERS)
    doc["name"] = "other"
    doc["source"] = {"dataSourceId": "S1", "table": "other"}
    doc["fields"].append({"name": name, **extra})
    return doc


def _code(call: object) -> str:
    with pytest.raises(refusals.ModelError) as caught:
        call()  # type: ignore[operator]
    return caught.value.code


def test_field_filterable_flag() -> None:
    dataset = _catalog().get_dataset("N1", "orders")
    by_name = {f.name: f for f in dataset.fields}
    assert by_name["status"].filterable is True
    assert by_name["order_id"].filterable is False
    stored = {f["name"]: f for f in encode_dataset(dataset)["fields"]}
    assert stored["status"]["filterable"] is True
    assert "filterable" not in stored["order_id"]
    assert _code(lambda: _catalog().create_dataset("N1", _field("x", datatype="string", filterable="yes"))) == (
        refusals.SCHEMA_VALIDATION
    )


def test_field_scale() -> None:
    amount = {f.name: f for f in _catalog().get_dataset("N1", "orders").fields}["amount"]
    assert amount.scale == 2
    for bad in (
        {"datatype": "decimal", "scale": -1},
        {"datatype": "decimal", "scale": True},
        {"datatype": "decimal", "scale": "2"},
        {"datatype": "string", "scale": 2},
    ):
        assert _code(lambda bad=bad: _catalog().create_dataset("N1", _field("x", **bad))) == refusals.SCHEMA_VALIDATION


def test_metric_scale_and_grain() -> None:
    catalog = _catalog()
    doc = {
        "name": "avg_spend",
        "dataset": "orders",
        "measure": {"agg": "AVG", "field": "orders.amount"},
        "scale": 8,
        "grain": "MEMBER",
    }
    metric = catalog.get_metric("N1", catalog.create_metric("N1", doc, "P").metric_id)
    assert (metric.scale, metric.grain) == (8, "MEMBER")
    assert {k: encode_metric(metric)[k] for k in ("scale", "grain")} == {"scale": 8, "grain": "MEMBER"}
    plain = catalog.create_metric(
        "N1", {"name": "total", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    assert (plain.scale, plain.grain) == (None, "FACT")
    assert "grain" not in encode_metric(plain) and "scale" not in encode_metric(plain)
    assert _code(lambda: catalog.create_metric("N1", {**doc, "name": "x", "grain": "ROW"}, "P")) == (
        refusals.SCHEMA_VALIDATION
    )
    assert _code(lambda: catalog.create_metric("N1", {**doc, "name": "y", "scale": -2}, "P")) == (
        refusals.SCHEMA_VALIDATION
    )


def test_relationship_probe_runs_on_create_and_revise_and_is_persisted() -> None:
    calls: list[tuple[str, str]] = []
    results = [
        ProbeResult(demoted=True, warnings=("orders_to_customers: customer_id repeats on customers",)),
        ProbeResult(demoted=False, warnings=()),
    ]

    def probe(catalog: Catalog, namespace: str, relationship: object) -> ProbeResult:
        calls.append((namespace, relationship.name))  # type: ignore[attr-defined]
        return results[len(calls) - 1]

    catalog = _catalog(probe)
    created = catalog.create_relationship("N1", REL)
    assert calls == [("N1", "orders_to_customers")]
    assert (created.demoted, created.warnings) == (True, ("orders_to_customers: customer_id repeats on customers",))
    reread = catalog.get_relationship("N1", "orders_to_customers")
    assert reread.demoted and reread.warnings == created.warnings
    revised = catalog.update("N1", "relationship", "orders_to_customers", REL, expected_revision=1, principal="Q")
    assert calls[-1] == ("N1", "orders_to_customers")
    assert (revised.demoted, revised.warnings) == (False, ())
    assert len(calls) == 2


def test_without_a_probe_relationships_are_not_demoted() -> None:
    created = _catalog().create_relationship("N1", REL)
    assert (created.demoted, created.warnings) == (False, ())


def test_a_failing_probe_is_typed_without_the_executor_text() -> None:
    def probe(catalog: Catalog, namespace: str, relationship: object) -> ProbeResult:
        raise RuntimeError("could not connect to 10.1.2.3:5432 as svc password=hunter2")

    catalog = _catalog(probe)
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_relationship("N1", REL)
    assert caught.value.code == refusals.REGISTRATION_PROBE_FAILED
    assert "10.1.2.3" not in str(caught.value) and "hunter2" not in str(caught.value)
    assert "RuntimeError" in caught.value.message
    assert catalog.relationship_names("N1") == []
