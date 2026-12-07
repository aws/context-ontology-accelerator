# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Relationship keys, reachable entity dimensions and comparisons preserve their types."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit


def _catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "customer_id", "datatype": "string"},
                {"name": "email", "datatype": "string"},
                {"name": "amount", "datatype": "decimal"},
                {"name": "paid", "datatype": "boolean"},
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
                {"name": "email", "datatype": "string"},
                {"name": "region", "datatype": "string", "dimension": True},
            ],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "staff",
            "source": {"dataSourceId": "S1", "table": "staff"},
            "primaryKey": ["staff_id"],
            "fields": [
                {"name": "staff_id", "datatype": "string"},
                {"name": "team", "datatype": "string", "dimension": True},
            ],
        },
    )
    return catalog


def _rel(**changes: object) -> dict:
    return {
        "name": "orders_to_customers",
        "from": "orders",
        "to": "customers",
        "cardinality": "MANY_TO_ONE",
        "fromColumns": ["customer_id"],
        "toColumns": ["customer_id"],
        **changes,
    }


def _code(call: object) -> str:
    with pytest.raises(refusals.ModelError) as caught:
        call()  # type: ignore[operator]
    return caught.value.code


def test_many_to_one_must_land_on_the_one_sides_primary_key() -> None:
    catalog = _catalog()
    assert _code(lambda: catalog.create_relationship("N1", _rel(fromColumns=["email"], toColumns=["email"]))) == (
        refusals.SCHEMA_VALIDATION
    )
    assert catalog.create_relationship("N1", _rel()).name == "orders_to_customers"


def test_one_to_one_needs_keys_on_both_sides() -> None:
    catalog = _catalog()
    assert (
        _code(lambda: catalog.create_relationship("N1", _rel(cardinality="ONE_TO_ONE"))) == refusals.SCHEMA_VALIDATION
    )


def test_entity_dimensions_must_be_reachable_from_its_dataset() -> None:
    catalog = _catalog()
    catalog.create_relationship("N1", _rel())
    doc = {
        "name": "order",
        "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["order_id"]},
        "dimensions": ["staff.team"],
    }
    assert _code(lambda: catalog.create_entity("N1", doc)) == refusals.UNREACHABLE_DIMENSION
    reachable = catalog.create_entity("N1", {**doc, "dimensions": ["customers.region"]})
    assert reachable.dimensions == ("customers.region",)


@pytest.mark.parametrize(
    "predicate",
    ["amount = 'ten'", "paid = 1", "customer_id = TRUE", "amount >= :tier", "paid = :floor"],
)
def test_comparison_value_type_must_fit_the_field(predicate: str) -> None:
    catalog = _catalog()
    doc = {
        "name": "s",
        "scope": {"dataset": "orders"},
        "parameters": [{"name": "tier", "type": "enum", "allowedValues": ["a"]}, {"name": "floor", "type": "number"}],
        "body": {"sql": {"predicate": predicate}},
    }
    assert _code(lambda: catalog.create_segment("N1", doc)) == refusals.SCHEMA_VALIDATION


def test_fitting_comparisons_are_admitted() -> None:
    catalog = _catalog()
    doc = {
        "name": "s",
        "scope": {"dataset": "orders"},
        "parameters": [{"name": "tier", "type": "enum", "allowedValues": ["a"]}, {"name": "floor", "type": "number"}],
        "body": {"sql": {"predicate": "amount >= :floor AND paid = TRUE AND email = :tier AND amount < 10"}},
    }
    assert catalog.create_segment("N1", doc).name == "s"
