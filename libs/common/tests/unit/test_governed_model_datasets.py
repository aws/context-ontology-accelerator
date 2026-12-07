# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Datasets and fields as stored objects, and the language check of their sources."""

from __future__ import annotations

import copy

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import encode_dataset
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

ORDERS = {
    "name": "orders",
    "source": {"dataSourceId": "S1", "table": "public.orders"},
    "primaryKey": ["order_id"],
    "fields": [
        {"name": "order_id", "datatype": "string"},
        {"name": "customer_id", "datatype": "string"},
        {"name": "amount", "datatype": "decimal"},
        {"name": "status", "datatype": "string", "dimension": True},
        {"name": "order_date", "datatype": "date", "dimension": {"isTime": True}},
    ],
}


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    catalog.register_source("N2", Source(data_source_id="S2", language="sql", dialect="POSTGRESQL"))
    return catalog


def _orders(**changes: object) -> dict:
    doc = copy.deepcopy(ORDERS)
    doc.update(changes)
    return doc


def _with_field(field: dict) -> dict:
    doc = copy.deepcopy(ORDERS)
    doc["fields"].append(field)
    return doc


def _refused(code: str, doc: dict, namespace: str = "N1") -> None:
    catalog = _catalog()
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_dataset(namespace, doc)
    assert caught.value.code == code
    with pytest.raises(refusals.ModelError) as missing:
        catalog.get_dataset(namespace, doc.get("name", ""))
    assert missing.value.code == refusals.UNKNOWN_REFERENCE


def test_dataset_create_readback() -> None:
    catalog = _catalog()
    created = catalog.create_dataset("N1", ORDERS)
    read = catalog.get_dataset("N1", "orders")
    assert read == created
    assert read.source.data_source_id == "S1"
    assert read.source.table == "public.orders"
    assert read.primary_key == ("order_id",)
    assert encode_dataset(read) == encode_dataset(created)
    assert encode_dataset(read)["fields"][2] == {"name": "amount", "datatype": "decimal", "expr": {"column": "amount"}}


def test_dataset_name_unique_in_namespace() -> None:
    catalog = _catalog()
    catalog.create_dataset("N1", ORDERS)
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_dataset("N1", ORDERS)
    assert caught.value.code == refusals.DUPLICATE_NAME


def test_dataset_unregistered_source_refused() -> None:
    _refused(refusals.INVALID_DATASET, _orders(source={"dataSourceId": "nope", "table": "orders"}))


def test_dataset_source_of_another_namespace_refused() -> None:
    _refused(refusals.INVALID_DATASET, _orders(source={"dataSourceId": "S2", "table": "orders"}))


def test_dataset_undeclared_primary_key_field_refused() -> None:
    _refused(refusals.SCHEMA_VALIDATION, _orders(primaryKey=["missing"]))


@pytest.mark.parametrize("authority", ["endpoint", "graph", "predicates"])
def test_dataset_authority_fields_refused(authority: str) -> None:
    _refused(refusals.UNDECLARED_FIELD, _orders(source={"dataSourceId": "S1", "table": "orders", authority: "x"}))
    _refused(refusals.UNDECLARED_FIELD, _orders(**{authority: "x"}))


def test_dataset_needs_exactly_one_of_table_or_graph_class() -> None:
    _refused(refusals.SCHEMA_VALIDATION, _orders(source={"dataSourceId": "S1"}))
    both = {"dataSourceId": "S1", "table": "orders", "graphClass": "https://example.test/Order"}
    _refused(refusals.SCHEMA_VALIDATION, _orders(source=both))


def test_graph_dataset_fields_carry_predicates() -> None:
    catalog = Catalog()
    catalog.register_source("N1", Source(data_source_id="G1", language="sparql", dialect="1.1"))
    doc = {
        "name": "members",
        "source": {"dataSourceId": "G1", "graphClass": "https://example.test/Member"},
        "primaryKey": ["member"],
        "fields": [
            {"name": "member", "datatype": "iri"},
            {"name": "region", "datatype": "string", "expr": {"predicate": "https://example.test/region"}},
        ],
    }
    created = catalog.create_dataset("N1", doc)
    assert catalog.get_dataset("N1", "members") == created
    assert encode_dataset(created)["fields"][1]["expr"] == {"predicate": "https://example.test/region"}


def test_fields_readback_datatype_dimension_and_time_role() -> None:
    dataset = _catalog().create_dataset("N1", ORDERS)
    by_name = {f.name: f for f in dataset.fields}
    assert by_name["amount"].datatype == "decimal"
    assert by_name["amount"].dimension is None
    assert by_name["status"].dimension is not None
    assert not by_name["status"].dimension.is_time
    assert by_name["order_date"].dimension is not None
    assert by_name["order_date"].dimension.is_time


def test_field_unknown_datatype_refused() -> None:
    _refused(refusals.SCHEMA_VALIDATION, _with_field({"name": "x", "datatype": "money"}))


def test_field_duplicate_name_refused() -> None:
    _refused(refusals.DUPLICATE_NAME, _with_field({"name": "amount", "datatype": "decimal"}))


def test_field_is_time_on_non_time_type_refused() -> None:
    _refused(
        refusals.SCHEMA_VALIDATION, _with_field({"name": "x", "datatype": "string", "dimension": {"isTime": True}})
    )


def test_field_unknown_member_refused() -> None:
    _refused(refusals.UNDECLARED_FIELD, _with_field({"name": "x", "datatype": "string", "colour": "red"}))
    dim = {"isTime": False, "colour": "red"}
    _refused(refusals.UNDECLARED_FIELD, _with_field({"name": "x", "datatype": "string", "dimension": dim}))


def test_dimension_multivalued_flag_declaration() -> None:
    dataset = _catalog().create_dataset(
        "N1", _with_field({"name": "region", "datatype": "string", "dimension": {"multiValued": True}})
    )
    by_name = {f.name: f for f in dataset.fields}
    assert by_name["region"].dimension.multi_valued is True
    assert by_name["status"].dimension.multi_valued is False
    bad = {"name": "region", "datatype": "string", "dimension": {"multiValued": "yes"}}
    _refused(refusals.SCHEMA_VALIDATION, _with_field(bad))


def test_time_field_grain_declarations() -> None:
    time_dim = {"isTime": True, "grains": ["DAY", "WEEK", "MONTH", "QUARTER", "YEAR"], "defaultGrain": "MONTH"}
    dataset = _catalog().create_dataset(
        "N1", _with_field({"name": "shipped", "datatype": "date", "dimension": time_dim})
    )
    shipped = {f.name: f for f in dataset.fields}["shipped"]
    assert shipped.dimension.grains == ("DAY", "WEEK", "MONTH", "QUARTER", "YEAR")
    assert shipped.dimension.default_grain == "MONTH"
    for bad in (
        {"isTime": True, "grains": ["FORTNIGHT"]},
        {"isTime": True, "grains": ["DAY"], "defaultGrain": "MONTH"},
        {"grains": ["DAY"]},
        {"isTime": True, "defaultGrain": "EON"},
    ):
        _refused(refusals.SCHEMA_VALIDATION, _with_field({"name": "shipped", "datatype": "date", "dimension": bad}))


def test_dimension_unknown_group_declaration() -> None:
    declared = {"name": "region", "datatype": "string", "dimension": {"missing": "UNKNOWN_GROUP"}}
    dataset = _catalog().create_dataset("N1", _with_field(declared))
    by_name = {f.name: f for f in dataset.fields}
    assert by_name["region"].dimension.missing == "UNKNOWN_GROUP"
    assert by_name["status"].dimension.missing is None
    bad = {"name": "region", "datatype": "string", "dimension": {"missing": "DROP"}}
    _refused(refusals.SCHEMA_VALIDATION, _with_field(bad))


def test_time_field_stored_timezone_declaration() -> None:
    local = {"name": "local", "datatype": "dateTime", "dimension": {"isTime": True, "storedTimezone": "Europe/London"}}
    stamped = {"name": "stamped", "datatype": "dateTimeStamp", "dimension": {"isTime": True}}
    bare = {"name": "bare", "datatype": "dateTime", "dimension": {"isTime": True}}
    doc = copy.deepcopy(ORDERS)
    doc["fields"] += [local, stamped, bare]
    by_name = {f.name: f for f in _catalog().create_dataset("N1", doc).fields}
    assert by_name["local"].dimension.stored_timezone == "Europe/London"
    assert by_name["local"].time_queryable
    assert by_name["stamped"].time_queryable
    assert not by_name["bare"].time_queryable
    assert not by_name["order_date"].time_queryable
    bad = {"name": "local", "datatype": "dateTime", "dimension": {"isTime": True, "storedTimezone": "Mars/Olympus"}}
    _refused(refusals.SCHEMA_VALIDATION, _with_field(bad))


@pytest.mark.parametrize("language", ["openCypher", "gremlin", ""])
def test_unknown_or_unimplemented_source_language_refused(language: str) -> None:
    catalog = Catalog()
    with pytest.raises(refusals.ModelError) as caught:
        catalog.register_source("N1", Source(data_source_id="X", language=language, dialect=""))
    assert caught.value.code == refusals.UNSUPPORTED_KIND
    _refused_doc = _orders(source={"dataSourceId": "X", "table": "orders"})
    with pytest.raises(refusals.ModelError) as unregistered:
        catalog.create_dataset("N1", _refused_doc)
    assert unregistered.value.code == refusals.INVALID_DATASET


AFF = "https://example.test/affinity/schema/"
RECORDS = {
    "name": "app_affinities",
    "source": {"dataSourceId": "G1", "graphClass": f"{AFF}Affinity"},
    "primaryKey": ["affinity"],
    "fields": [
        {"name": "affinity", "datatype": "iri"},
        {
            "name": "target",
            "datatype": "iri",
            "expr": {"predicate": f"{AFF}target"},
            "filterable": True,
            "entityClass": f"{AFF}App",
        },
        {"name": "score", "datatype": "decimal", "expr": {"predicate": f"{AFF}score"}, "scale": 2},
    ],
}


def _graph_catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source(data_source_id="G1", language="sparql", dialect="1.1"))
    return catalog


def test_an_iri_field_may_declare_the_class_of_its_values() -> None:
    """A governed IRI field keeps entityClass on reads and stores it only when set."""
    created = _graph_catalog().create_dataset("N1", RECORDS)
    target = next(f for f in created.fields if f.name == "target")
    assert target.entity_class == f"{AFF}App"
    stored = encode_dataset(created)["fields"]
    assert stored[1]["entityClass"] == f"{AFF}App"
    assert "entityClass" not in stored[0]
    assert next(f for f in created.fields if f.name == "affinity").entity_class is None


def test_a_dataset_without_entity_class_is_stored_byte_identically() -> None:
    doc = copy.deepcopy(RECORDS)
    del doc["fields"][1]["entityClass"]
    assert encode_dataset(_graph_catalog().create_dataset("N1", doc)) == doc


@pytest.mark.parametrize(
    ("change", "where"),
    [({"datatype": "string"}, "entityClass applies to iri fields only"), ({"entityClass": "not an iri"}, "")],
)
def test_entity_class_is_an_iri_on_an_iri_field(change: dict, where: str) -> None:
    doc = copy.deepcopy(RECORDS)
    doc["fields"][1].update(change)
    with pytest.raises(refusals.ModelError) as caught:
        _graph_catalog().create_dataset("N1", doc)
    assert caught.value.code == refusals.SCHEMA_VALIDATION
    assert where in caught.value.message
