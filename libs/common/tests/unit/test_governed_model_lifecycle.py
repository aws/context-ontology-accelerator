# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Revisions, dependents and stored-record hygiene."""

from __future__ import annotations

import copy
import json

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import encode_dataset
from coa_common.governed_model.entities import encode_entity
from coa_common.governed_model.metrics import encode_metric
from coa_common.governed_model.relationships import encode_relationship
from coa_common.governed_model.segments import encode_segment
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

ORDERS = {
    "name": "orders",
    "source": {"dataSourceId": "S1", "table": "orders"},
    "primaryKey": ["order_id"],
    "fields": [
        {"name": "order_id", "datatype": "string"},
        {"name": "customer_id", "datatype": "string"},
        {"name": "amount", "datatype": "decimal"},
    ],
}
CUSTOMERS = {
    "name": "customers",
    "source": {"dataSourceId": "S1", "table": "customers"},
    "primaryKey": ["customer_id"],
    "fields": [
        {"name": "customer_id", "datatype": "string"},
        {"name": "region", "datatype": "string", "dimension": True},
        {"name": "is_test", "datatype": "boolean"},
    ],
}
REL = {
    "name": "orders_to_customers",
    "from": "orders",
    "to": "customers",
    "cardinality": "MANY_TO_ONE",
    "fromColumns": ["customer_id"],
    "toColumns": ["customer_id"],
}
PROFILES = {
    "name": "profiles",
    "source": {"dataSourceId": "S1", "table": "profiles"},
    "primaryKey": ["customer_id"],
    "fields": [{"name": "customer_id", "datatype": "string"}],
}
PROFILE_REL = {
    "name": "customers_to_profiles",
    "from": "customers",
    "to": "profiles",
    "cardinality": "MANY_TO_ONE",
    "fromColumns": ["customer_id"],
    "toColumns": ["customer_id"],
}
ENTITY = {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
REVENUE = {
    "name": "revenue",
    "dataset": "orders",
    "measure": {"agg": "SUM", "field": "orders.amount"},
    "allowedDimensions": ["customers.region"],
}


def _world() -> tuple[Catalog, dict[str, str]]:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    catalog.create_dataset("N1", ORDERS)
    catalog.create_dataset("N1", CUSTOMERS)
    catalog.create_relationship("N1", REL)
    catalog.create_dataset("N1", PROFILES)
    catalog.create_relationship("N1", PROFILE_REL)
    entity = catalog.create_entity("N1", ENTITY)
    segment = catalog.create_segment(
        "N1",
        {"name": "real", "scope": {"entityId": entity.entity_id}, "body": {"sql": {"predicate": "is_test = FALSE"}}},
    )
    metric = catalog.create_metric("N1", REVENUE, principal="P")
    return catalog, {"entity": entity.entity_id, "segment": segment.segment_id, "metric": metric.metric_id}


def _current(catalog: Catalog, kind: str, key: str) -> dict:
    encoders = {
        "dataset": lambda: encode_dataset(catalog.get_dataset("N1", key)),
        "relationship": lambda: encode_relationship(catalog.get_relationship("N1", key)),
        "entity": lambda: encode_entity(catalog.get_entity("N1", key)),
        "segment": lambda: encode_segment(catalog.get_segment("N1", key)),
        "metric": lambda: encode_metric(catalog.get_metric("N1", key)),
    }
    return encoders[kind]()


def _key(ids: dict[str, str], kind: str) -> str:
    return {"dataset": "customers", "relationship": "orders_to_customers"}.get(kind) or ids[kind]


def _edit(kind: str, doc: dict) -> dict:
    doc = copy.deepcopy(doc)
    if kind == "dataset":
        doc["fields"].append({"name": "note", "datatype": "string"})
    elif kind == "relationship":
        doc["cardinality"] = "ONE_TO_ONE"
    elif kind == "entity":
        doc["matching"] = {"subject": ["clients"], "numeric": []}
    elif kind == "segment":
        doc["body"] = {"sql": {"predicate": "is_test = TRUE"}}
    else:
        doc["unit"] = "EUR"
    return doc


@pytest.mark.parametrize("kind", ["dataset", "relationship", "entity", "segment", "metric"])
def test_concurrent_publish_one_winner_per_kind(kind: str) -> None:
    catalog, ids = _world()
    key = "customers_to_profiles" if kind == "relationship" else _key(ids, kind)
    seen = catalog.revision("N1", kind, key)
    assert seen == 1
    winner = _edit(kind, _current(catalog, kind, key))
    loser = copy.deepcopy(_current(catalog, kind, key))
    digest_1 = catalog.revision_digest("N1", kind, key, 1)
    catalog.update("N1", kind, key, winner, expected_revision=seen, principal="Q")
    assert catalog.revision("N1", kind, key) == 2
    before = catalog.store_digest()
    with pytest.raises(refusals.ModelError) as caught:
        catalog.update("N1", kind, key, loser, expected_revision=seen, principal="R")
    assert caught.value.code == refusals.REVISION_CONFLICT
    assert catalog.store_digest() == before
    assert catalog.revision_digest("N1", kind, key, 1) == digest_1
    assert catalog.revision_digest("N1", kind, key, 2) != digest_1


def test_update_records_principal_but_keeps_definer() -> None:
    catalog, ids = _world()
    doc = {**_current(catalog, "metric", ids["metric"]), "governance": {"businessOwner": "finance"}}
    updated = catalog.update("N1", "metric", ids["metric"], doc, expected_revision=1, principal="Q")
    assert (updated.defined_by, updated.updated_by) == ("P", "Q")
    assert updated.governance.business_owner == "finance"


def test_rename_keeps_metric_id_and_recreate_does_not() -> None:
    catalog, ids = _world()
    renamed = catalog.update("N1", "metric", ids["metric"], {**REVENUE, "name": "net_revenue"}, 1, "Q")
    assert renamed.metric_id == ids["metric"]
    assert renamed.name == "net_revenue"
    catalog.delete("N1", "metric", ids["metric"])
    recreated = catalog.create_metric("N1", REVENUE, principal="P")
    assert recreated.metric_id != ids["metric"]


@pytest.mark.parametrize(
    ("kind", "dependent"),
    [("entity", "segment"), ("dataset", "entity"), ("relationship", "metric")],
)
def test_delete_referenced_object_refused_names_dependents(kind: str, dependent: str) -> None:
    catalog, ids = _world()
    before = catalog.store_digest()
    with pytest.raises(refusals.ModelError) as caught:
        catalog.delete("N1", kind, _key(ids, kind))
    assert caught.value.code == refusals.IN_USE
    assert ids.get(dependent, "") in caught.value.dependents or any(dependent in d for d in caught.value.dependents)
    assert catalog.store_digest() == before
    assert catalog.get_metric("N1", ids["metric"]).allowed_dimensions == ("customers.region",)


def test_removing_a_used_field_refused() -> None:
    catalog, ids = _world()
    orders = _current(catalog, "dataset", "orders")
    orders["fields"] = [f for f in orders["fields"] if f["name"] != "amount"]
    with pytest.raises(refusals.ModelError) as caught:
        catalog.update("N1", "dataset", "orders", orders, expected_revision=1, principal="Q")
    assert caught.value.code == refusals.IN_USE
    assert f"metric:{ids['metric']}" in caught.value.dependents
    assert catalog.revision("N1", "dataset", "orders") == 1


def test_unreferenced_object_can_be_deleted() -> None:
    catalog, ids = _world()
    catalog.delete("N1", "metric", ids["metric"])
    assert ids["metric"] not in catalog.metric_ids("N1")


def test_read_paths_leave_store_digest_unchanged() -> None:
    catalog, ids = _world()
    before = catalog.store_digest()
    catalog.metrics("N1")
    catalog.segments("N1")
    catalog.entities("N1")
    catalog.relationships("N1")
    catalog.datasets("N1")
    catalog.listing("N1")
    assert catalog.store_digest() == before


def test_format_version_lowest_and_newer_refused() -> None:
    catalog, ids = _world()
    assert catalog.format_version("N1", "metric", ids["metric"]) == 1
    raw = json.loads(catalog.raw("N1", "metric", ids["metric"]))
    raw["formatVersion"] = 2
    catalog.load_raw("N1", "metric", ids["metric"], json.dumps(raw))
    with pytest.raises(refusals.ModelError) as caught:
        catalog.get_metric("N1", ids["metric"])
    assert caught.value.code == refusals.SCHEMA_VALIDATION


@pytest.mark.parametrize("kind", ["dataset", "relationship", "entity", "segment", "metric"])
def test_corrupt_record_listed_flagged(kind: str) -> None:
    catalog, ids = _world()
    catalog.load_raw("N1", kind, "corrupt_key", '{"formatVersion": 1, "kind": "x", "document": {"joins": [{"x": 1}]}}')
    listing = catalog.listing("N1")
    flagged = [e for e in listing if e.key == "corrupt_key"]
    assert len(flagged) == 1
    assert (flagged[0].kind, flagged[0].status, flagged[0].code) == (kind, "corrupt", refusals.CORRUPT_RECORD)
    assert {e.key for e in listing if e.status == "ok"} >= {"orders", "customers", ids["metric"], ids["segment"]}
    getters = {
        "dataset": catalog.get_dataset,
        "relationship": catalog.get_relationship,
        "entity": catalog.get_entity,
        "segment": catalog.get_segment,
        "metric": catalog.get_metric,
    }
    with pytest.raises(refusals.ModelError) as caught:
        getters[kind]("N1", "corrupt_key")
    assert caught.value.code == refusals.CORRUPT_RECORD
