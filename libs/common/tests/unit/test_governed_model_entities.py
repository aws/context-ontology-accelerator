# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Entities (member spaces) as stored objects."""

from __future__ import annotations

import re

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.entities import RdfIriIdentity, SqlKeyIdentity, encode_entity
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
CUSTOMERS = {
    "name": "customers",
    "source": {"dataSourceId": "S1", "table": "public.customers"},
    "primaryKey": ["customer_id"],
    "fields": [
        {"name": "customer_id", "datatype": "string"},
        {"name": "email", "datatype": "string"},
        {"name": "region", "datatype": "string", "dimension": True},
    ],
}
MEMBERS = {
    "name": "members",
    "source": {"dataSourceId": "G1", "graphClass": "https://example.test/Member"},
    "primaryKey": ["member"],
    "fields": [{"name": "member", "datatype": "iri"}],
}
SQL_ENTITY = {
    "name": "customer",
    "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]},
    "dimensions": ["customers.region"],
    "matching": {"subject": ["customers"], "numeric": []},
}
RDF_ENTITY = {
    "name": "member",
    "identity": {"kind": "RDF_IRI", "class": "https://example.test/Member", "memberVariable": "member"},
}


def _catalog() -> Catalog:
    catalog = Catalog()
    for namespace in ("N1", "N2"):
        catalog.register_source(namespace, Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
        catalog.register_source(namespace, Source(data_source_id="G1", language="sparql", dialect="1.1"))
    catalog.create_dataset("N1", CUSTOMERS)
    catalog.create_dataset("N1", MEMBERS)
    return catalog


def _refused(code: str, doc: dict, catalog: Catalog | None = None, namespace: str = "N1") -> None:
    catalog = catalog or _catalog()
    before = catalog.entity_ids(namespace)
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_entity(namespace, doc)
    assert caught.value.code == code
    assert catalog.entity_ids(namespace) == before


def test_entity_create_readback_sql_key() -> None:
    catalog = _catalog()
    created = catalog.create_entity("N1", SQL_ENTITY)
    assert ULID.match(created.entity_id)
    read = catalog.get_entity("N1", created.entity_id)
    assert read == created
    assert read.identity == SqlKeyIdentity(dataset="customers", key=("customer_id",))
    assert read.dimensions == ("customers.region",)
    assert encode_entity(read)["identity"] == SQL_ENTITY["identity"]


def test_entity_create_readback_rdf_iri() -> None:
    catalog = _catalog()
    created = catalog.create_entity("N1", RDF_ENTITY)
    read = catalog.get_entity("N1", created.entity_id)
    assert read == created
    assert read.identity == RdfIriIdentity(class_iri="https://example.test/Member", member_variable="member")
    assert encode_entity(read)["identity"] == RDF_ENTITY["identity"]


def test_entity_ids_are_server_generated_and_distinct() -> None:
    catalog = _catalog()
    first = catalog.create_entity("N1", SQL_ENTITY)
    second = catalog.create_entity("N1", RDF_ENTITY)
    assert first.entity_id != second.entity_id
    _refused(refusals.UNDECLARED_FIELD, {**RDF_ENTITY, "name": "other", "entityId": "01ARZ3NDEKTSV4RRFFQ69G5FAV"})


def test_entity_dataset_must_exist_in_namespace() -> None:
    missing = {**SQL_ENTITY, "identity": {"kind": "SQL_KEY", "dataset": "nope", "key": ["customer_id"]}}
    _refused(refusals.UNKNOWN_REFERENCE, missing)
    _refused(refusals.UNKNOWN_REFERENCE, SQL_ENTITY, namespace="N2")


def test_entity_rdf_class_must_be_a_declared_dataset_class() -> None:
    other = {**RDF_ENTITY, "identity": {**RDF_ENTITY["identity"], "class": "https://example.test/Other"}}
    _refused(refusals.UNKNOWN_REFERENCE, other)


def test_entity_key_must_be_declared_fields() -> None:
    bad = {**SQL_ENTITY, "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["nope"]}}
    _refused(refusals.SCHEMA_VALIDATION, bad)


def test_entity_dimensions_must_be_declared_dimensions() -> None:
    _refused(refusals.UNKNOWN_REFERENCE, {**SQL_ENTITY, "dimensions": ["customers.nope"]})
    _refused(refusals.SCHEMA_VALIDATION, {**SQL_ENTITY, "dimensions": ["customers.email"]})


def test_entity_name_unique_in_namespace() -> None:
    catalog = _catalog()
    catalog.create_entity("N1", RDF_ENTITY)
    renamed_sql = {**SQL_ENTITY, "name": "member"}
    _refused(refusals.DUPLICATE_NAME, renamed_sql, catalog)


@pytest.mark.parametrize(
    ("first_key", "second_key"),
    [(["customer_id"], ["email"]), (["email"], ["customer_id"]), (["customer_id"], ["customer_id"])],
)
def test_conflicting_entity_refused_order_independent(first_key: list[str], second_key: list[str]) -> None:
    catalog = _catalog()
    catalog.create_entity("N1", {**SQL_ENTITY, "identity": {**SQL_ENTITY["identity"], "key": first_key}})
    second = {**SQL_ENTITY, "name": "customer_2", "identity": {**SQL_ENTITY["identity"], "key": second_key}}
    _refused(refusals.CONFLICTING_ENTITY, second, catalog)


def test_conflicting_rdf_entity_on_same_class_refused() -> None:
    catalog = _catalog()
    catalog.create_entity("N1", RDF_ENTITY)
    other = {"name": "member_2", "identity": {**RDF_ENTITY["identity"], "memberVariable": "m"}}
    _refused(refusals.CONFLICTING_ENTITY, other, catalog)


@pytest.mark.parametrize("kind", ["PG_NODE", "sql_key", "IRI", ""])
def test_unknown_identity_kind_refused_not_coerced(kind: str) -> None:
    _refused(refusals.UNSUPPORTED_KIND, {**SQL_ENTITY, "identity": {**SQL_ENTITY["identity"], "kind": kind}})


def test_identity_members_are_per_kind() -> None:
    sql_with_class = {**SQL_ENTITY["identity"], "class": "https://example.test/Member"}
    _refused(refusals.UNDECLARED_FIELD, {**SQL_ENTITY, "identity": sql_with_class})
    rdf_with_key = {**RDF_ENTITY["identity"], "key": ["member"]}
    _refused(refusals.UNDECLARED_FIELD, {**RDF_ENTITY, "identity": rdf_with_key})


def test_entity_get_unknown_id_refused() -> None:
    with pytest.raises(refusals.ModelError) as caught:
        _catalog().get_entity("N1", "01ARZ3NDEKTSV4RRFFQ69G5FAV")
    assert caught.value.code == refusals.UNKNOWN_REFERENCE
