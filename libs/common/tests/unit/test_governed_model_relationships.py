# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Namespace relationships from the many side to the one side."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.relationships import encode_relationship
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit


def _table(name: str, source: str, *fields: str) -> dict:
    return {
        "name": name,
        "source": {"dataSourceId": source, "table": name},
        "primaryKey": [fields[0]],
        "fields": [{"name": f, "datatype": "string"} for f in fields],
    }


def _graph(name: str, cls: str) -> dict:
    return {
        "name": name,
        "source": {"dataSourceId": "G1", "graphClass": cls},
        "primaryKey": ["node"],
        "fields": [{"name": "node", "datatype": "iri"}],
    }


ORDERS_TO_CUSTOMERS = {
    "name": "orders_to_customers",
    "from": "orders",
    "to": "customers",
    "fromColumns": ["customer_id"],
    "toColumns": ["customer_id"],
    "cardinality": "MANY_TO_ONE",
}
GRAPH_REL = {
    "name": "member_in_household",
    "from": "members",
    "to": "households",
    "cardinality": "MANY_TO_ONE",
    "graph": {"predicate": "https://example.test/household", "direction": "SUBJECT_TO_OBJECT"},
}


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    catalog.register_source("N1", Source(data_source_id="S9", language="sql", dialect="POSTGRESQL"))
    catalog.register_source("N1", Source(data_source_id="G1", language="sparql", dialect="1.1"))
    catalog.create_dataset("N1", _table("orders", "S1", "order_id", "customer_id"))
    catalog.create_dataset("N1", _table("customers", "S1", "customer_id", "region"))
    catalog.create_dataset("N1", _table("ledger", "S9", "entry_id", "customer_id"))
    catalog.create_dataset("N1", _graph("members", "https://example.test/Member"))
    catalog.create_dataset("N1", _graph("households", "https://example.test/Household"))
    return catalog


def _refused(code: str, doc: dict, catalog: Catalog | None = None) -> None:
    catalog = catalog or _catalog()
    before = catalog.relationship_names("N1")
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_relationship("N1", doc)
    assert caught.value.code == code
    assert catalog.relationship_names("N1") == before


def test_relationship_create_readback() -> None:
    catalog = _catalog()
    created = catalog.create_relationship("N1", ORDERS_TO_CUSTOMERS)
    read = catalog.get_relationship("N1", "orders_to_customers")
    assert read == created
    assert encode_relationship(read) == ORDERS_TO_CUSTOMERS
    assert catalog.relationship_names("N1") == ["orders_to_customers"]


def test_relationship_missing_dataset_refused() -> None:
    _refused(refusals.UNKNOWN_REFERENCE, {**ORDERS_TO_CUSTOMERS, "to": "nope"})
    _refused(refusals.UNKNOWN_REFERENCE, {**ORDERS_TO_CUSTOMERS, "from": "nope"})


def test_relationship_missing_column_refused() -> None:
    _refused(refusals.UNKNOWN_REFERENCE, {**ORDERS_TO_CUSTOMERS, "fromColumns": ["nope"]})
    _refused(refusals.UNKNOWN_REFERENCE, {**ORDERS_TO_CUSTOMERS, "toColumns": ["nope"]})


def test_relationship_column_count_mismatch_refused() -> None:
    _refused(refusals.SCHEMA_VALIDATION, {**ORDERS_TO_CUSTOMERS, "fromColumns": ["customer_id", "order_id"]})
    _refused(refusals.SCHEMA_VALIDATION, {**ORDERS_TO_CUSTOMERS, "fromColumns": [], "toColumns": []})


@pytest.mark.parametrize("cardinality", ["ONE_TO_MANY", "MANY_TO_MANY", "many_to_one", None])
def test_relationship_unsupported_cardinality_refused(cardinality: object) -> None:
    _refused(refusals.SCHEMA_VALIDATION, {**ORDERS_TO_CUSTOMERS, "cardinality": cardinality})


def test_one_to_one_admitted() -> None:
    catalog = _catalog()
    catalog.create_dataset("N1", _table("profiles", "S1", "customer_id", "bio"))
    one_to_one = {
        **ORDERS_TO_CUSTOMERS,
        "name": "customers_to_profiles",
        "from": "customers",
        "to": "profiles",
        "cardinality": "ONE_TO_ONE",
    }
    assert catalog.create_relationship("N1", one_to_one).cardinality == "ONE_TO_ONE"


def test_relationship_name_unique() -> None:
    catalog = _catalog()
    catalog.create_relationship("N1", ORDERS_TO_CUSTOMERS)
    _refused(refusals.DUPLICATE_NAME, ORDERS_TO_CUSTOMERS, catalog)


def test_cross_source_relationship_refused_same_source_admitted() -> None:
    cross = {**ORDERS_TO_CUSTOMERS, "name": "ledger_to_customers", "from": "ledger"}
    _refused(refusals.CROSS_SOURCE, cross)
    assert _catalog().create_relationship("N1", ORDERS_TO_CUSTOMERS).name == "orders_to_customers"


def test_relationship_language_subobjects() -> None:
    catalog = _catalog()
    graph = catalog.create_relationship("N1", GRAPH_REL)
    assert catalog.get_relationship("N1", "member_in_household") == graph
    assert graph.graph is not None
    assert graph.graph.predicate == "https://example.test/household"
    assert graph.from_columns == ()
    assert encode_relationship(graph) == GRAPH_REL
    columns = catalog.create_relationship("N1", ORDERS_TO_CUSTOMERS)
    assert columns.graph is None


def test_relationship_needs_one_form_matching_its_datasets() -> None:
    no_form = {k: v for k, v in ORDERS_TO_CUSTOMERS.items() if k not in ("fromColumns", "toColumns")}
    _refused(refusals.SCHEMA_VALIDATION, no_form)
    _refused(refusals.SCHEMA_VALIDATION, {**ORDERS_TO_CUSTOMERS, "graph": GRAPH_REL["graph"]})
    _refused(refusals.SCHEMA_VALIDATION, {**GRAPH_REL, "fromColumns": ["node"], "toColumns": ["node"]})
    bad_direction = {**GRAPH_REL, "graph": {**GRAPH_REL["graph"], "direction": "SIDEWAYS"}}
    _refused(refusals.SCHEMA_VALIDATION, bad_direction)
    _refused(refusals.UNDECLARED_FIELD, {**GRAPH_REL, "graph": {**GRAPH_REL["graph"], "hops": 2}})
    _refused(refusals.UNDECLARED_FIELD, {**ORDERS_TO_CUSTOMERS, "joinType": "LEFT"})


def test_reachable_many_to_one() -> None:
    catalog = _catalog()
    catalog.create_relationship("N1", ORDERS_TO_CUSTOMERS)
    assert catalog.reachable_datasets("N1", "orders") == {"orders", "customers"}
    assert catalog.reachable_datasets("N1", "customers") == {"customers"}
