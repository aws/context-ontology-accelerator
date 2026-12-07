# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On graph, an entity parameter may declare its allowed member IRIs.

Declared, they read back, discovery can offer them, and a value outside them is refused: ``not_in_enum`` in the
shared request validator (as for an enum), and at the governed binding. Every allowed value is an absolute IRI
(schema_validation otherwise), and a default must be one of them. Without the list any IRI is taken, as before.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from coa_common import request_conformance as rc
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.segments import check_value
from coa_common.governed_model.sources import Source
from coa_common.request_validation import validate_request

pytestmark = pytest.mark.unit

ID = "https://example.test/topic/"
ALLOWED = (f"{ID}jazz", f"{ID}sports")


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    fields = [{"name": "customer_id", "datatype": "string"}, {"name": "topic", "datatype": "string"}]
    source = {"dataSourceId": "S1", "table": "interests"}
    catalog.create_dataset(
        "N1", {"name": "interests", "source": source, "primaryKey": ["customer_id"], "fields": fields}
    )
    return catalog


def _segment(**parameter: Any) -> dict[str, Any]:
    param = {
        "name": "topic",
        "type": "entity",
        "entityClass": "https://example.test/Topic",
        "operator": "=",
        **parameter,
    }
    return {
        "name": "about",
        "scope": {"dataset": "interests"},
        "parameters": [param],
        "body": {"sql": {"predicate": "topic = :topic"}},
        "absence": "no_row_or_edge",
    }


def test_declared_allowed_values_read_back() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _segment(allowedValues=list(ALLOWED)))
    [segment] = catalog.segments("N1")
    assert segment.parameters[0].allowed_values == ALLOWED


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        ({"allowedValues": ["jazz"]}, "schema_validation"),
        ({"allowedValues": list(ALLOWED), "default": f"{ID}golf"}, "out_of_bounds"),
    ],
)
def test_a_bad_list_or_a_default_outside_it_is_refused(extra: dict[str, Any], code: str) -> None:
    with pytest.raises(ModelError) as refused:
        _catalog().create_segment("N1", _segment(**extra))
    assert refused.value.code == code


def test_the_governed_binding_refuses_a_value_outside_the_list() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _segment(allowedValues=list(ALLOWED)))
    parameter = catalog.segments("N1")[0].parameters[0]
    assert check_value(parameter, f"{ID}jazz", "topic") == f"{ID}jazz"
    with pytest.raises(ModelError):
        check_value(parameter, f"{ID}golf", "topic")


def _request_catalog(allowed: tuple[str, ...]) -> rc.Catalog:
    topic = rc.Parameter("topic", "entity", allowed_values=allowed, iri=True)
    segment = rc.Segment("about", "customers", "customer", {"topic": topic})
    return dataclasses.replace(rc.CATALOG, segments={**rc.CATALOG.segments, "about": segment})


@pytest.mark.parametrize(("value", "code"), [(f"{ID}jazz", None), (f"{ID}golf", "not_in_enum")])
def test_the_shared_validator_refuses_a_value_outside_a_declared_list(value: str, code: str | None) -> None:
    call = {**rc.SUM, "segments": [{"segment": "about", "params": {"topic": value}}]}
    refusal = validate_request(call, _request_catalog(ALLOWED))
    assert (refusal.code if refusal else None) == code


def test_without_a_list_any_iri_is_taken() -> None:
    call = {**rc.SUM, "segments": [{"segment": "about", "params": {"topic": f"{ID}golf"}}]}
    assert validate_request(call, _request_catalog(())) is None
