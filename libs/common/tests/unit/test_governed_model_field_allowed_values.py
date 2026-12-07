# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A dataset field may declare allowedValues, the values a filter on it may take.

The list is non-empty and each value has the field's datatype, with no coercion (a boolean field allows only true
and false, a number field only numbers). It round-trips; filters check it as their last step (not_in_enum).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import decode_dataset, encode_dataset
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit


def _dataset(field: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": "households",
        "source": {"dataSourceId": "S1", "table": "households"},
        "primaryKey": ["household_id"],
        "fields": [{"name": "household_id", "datatype": "string"}, {"name": "f", **field}],
    }


@pytest.mark.parametrize(
    ("field", "allowed"),
    [
        ({"datatype": "string", "allowedValues": ["Lakeside", "Metro East"]}, ("Lakeside", "Metro East")),
        ({"datatype": "integer", "allowedValues": [1, 2]}, (1, 2)),
        ({"datatype": "decimal", "allowedValues": [Decimal("0.5"), 1]}, (Decimal("0.5"), 1)),
        ({"datatype": "boolean", "allowedValues": [True]}, (True,)),
    ],
)
def test_allowed_values_are_declared_and_round_trip(field: dict[str, Any], allowed: tuple[Any, ...]) -> None:
    dataset = decode_dataset(_dataset({**field, "filterable": True}))
    assert dataset.fields[1].allowed_values == allowed
    assert decode_dataset(encode_dataset(dataset)).fields[1].allowed_values == allowed


def test_a_field_without_allowed_values_allows_any_value_of_its_type() -> None:
    assert decode_dataset(_dataset({"datatype": "string"})).fields[1].allowed_values == ()
    assert "allowedValues" not in encode_dataset(decode_dataset(_dataset({"datatype": "string"})))["fields"][1]


@pytest.mark.parametrize(
    "field",
    [
        {"datatype": "string", "allowedValues": []},
        {"datatype": "string", "allowedValues": "Lakeside"},
        {"datatype": "integer", "allowedValues": ["1"]},
        {"datatype": "boolean", "allowedValues": ["true"]},
        {"datatype": "decimal", "allowedValues": [True]},
        {"datatype": "string", "allowedValues": [None]},
    ],
    ids=["empty", "not-a-list", "string-for-integer", "string-for-boolean", "bool-for-decimal", "null"],
)
def test_allowed_values_must_be_a_list_of_the_fields_type(field: dict[str, Any]) -> None:
    with pytest.raises(ModelError) as raised:
        decode_dataset(_dataset(field))
    assert raised.value.code == "schema_validation"


def test_the_governed_import_keeps_allowed_values() -> None:
    """Legacy namespace imports preserve the filter catalog's allowedValues."""
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N", Source("S1", "sql", "POSTGRESQL"))
    doc = _dataset({"datatype": "string", "filterable": True, "allowedValues": ["Lakeside", "Metro East"]})
    report = import_namespace(
        catalog,
        "N",
        {"documents": [{"kind": "dataset", "key": "households", "document": doc}], "loss": []},
        principal="t",
    )
    assert report["imported"] == 1 and report["refused"] == []
    assert catalog.get_dataset("N", "households").fields[1].allowed_values == ("Lakeside", "Metro East")


def test_a_decimal_field_declares_its_precision_beside_its_scale() -> None:
    """Precision is modelled on decimal fields beside scale, and round-trips the governed import."""
    dataset = decode_dataset(_dataset({"datatype": "decimal", "precision": 10, "scale": 2}))
    assert (dataset.fields[1].precision, dataset.fields[1].scale) == (10, 2)
    assert decode_dataset(encode_dataset(dataset)).fields[1].precision == 10
    with pytest.raises(ModelError):
        decode_dataset(_dataset({"datatype": "string", "precision": 10}))
    with pytest.raises(ModelError):
        decode_dataset(_dataset({"datatype": "decimal", "precision": 2, "scale": 3}))
