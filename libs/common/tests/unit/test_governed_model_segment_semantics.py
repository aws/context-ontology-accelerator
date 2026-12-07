# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Each segment declares its comparison operator per compared parameter, and its absence semantics.

A parameter the body compares declares ``operator`` (one of >, >=, <, <=, =). For a number parameter (a
score threshold) the template default is strict ``>``, so any other operator needs ``operatorOverride: true``;
an enum or entity parameter is compared with ``=``. The declaration must be
exactly what the body compares with. A segment declares ``absence: no_row_or_edge`` (a missing row or edge
is not a member; a stored 0 or null is never assumed). With ``require_segment_semantics`` the catalog
refuses a segment missing either; without it, declarations are optional but always checked.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.segments import encode_segment
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

SQL_SEGMENT: dict[str, Any] = {
    "name": "app_affinity",
    "scope": {"dataset": "scores"},
    "parameters": [
        {"name": "app", "type": "enum", "allowedValues": ["youtube", "tiktok"], "operator": "="},
        {"name": "minScore", "type": "number", "minimum": "0", "maximum": "1", "operator": ">"},
    ],
    "absence": "no_row_or_edge",
    "body": {"sqlText": "app = :app AND score > :minScore"},
}
GRAPH_SEGMENT: dict[str, Any] = {
    "name": "app_affinity_graph",
    "scope": {"dataset": "households"},
    "parameters": [{"name": "minScore", "type": "number", "operator": ">"}],
    "absence": "no_row_or_edge",
    "body": {"sparql": "?member <https://example.test/score> ?s . FILTER (?s > ?minScore)"},
}


def _catalog(require: bool | None = False) -> Catalog:
    """``require=None`` builds the library default."""
    c = Catalog() if require is None else Catalog(require_segment_semantics=require)
    c.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    c.register_source("N1", Source("G1", "sparql", "1.1"))
    c.create_dataset(
        "N1",
        {
            "name": "scores",
            "source": {"dataSourceId": "S1", "table": "scores"},
            "primaryKey": ["household_id"],
            "fields": [
                {"name": "household_id", "datatype": "string"},
                {"name": "app", "datatype": "string"},
                {"name": "score", "datatype": "decimal"},
            ],
        },
    )
    c.create_dataset(
        "N1",
        {
            "name": "households",
            "source": {"dataSourceId": "G1", "graphClass": "https://example.test/Household"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    return c


def _variant(base: dict[str, Any], change: Any) -> dict[str, Any]:
    doc = copy.deepcopy(base)
    change(doc)
    return doc


@pytest.mark.parametrize("segment", [SQL_SEGMENT, GRAPH_SEGMENT], ids=["sql", "sparql"])
def test_a_declared_segment_is_admitted_and_its_declarations_round_trip(segment: dict[str, Any]) -> None:
    stored = _catalog(require=True).create_segment("N1", copy.deepcopy(segment))
    encoded = encode_segment(stored)
    assert encoded["absence"] == "no_row_or_edge"
    threshold = next(p for p in encoded["parameters"] if p["name"] == "minScore")
    assert threshold["operator"] == ">" and "operatorOverride" not in threshold


@pytest.mark.parametrize("segment", [SQL_SEGMENT, GRAPH_SEGMENT], ids=["sql", "sparql"])
def test_a_declared_operator_must_be_what_the_body_compares_with(segment: dict[str, Any]) -> None:
    def gte_declared(doc: dict[str, Any]) -> None:
        threshold = next(p for p in doc["parameters"] if p["name"] == "minScore")
        threshold.update(operator=">=", operatorOverride=True)

    with pytest.raises(ModelError) as raised:
        _catalog().create_segment("N1", _variant(segment, gte_declared))
    assert raised.value.code == "schema_validation" and "minScore" in str(raised.value)


def test_an_operator_other_than_the_template_needs_an_explicit_override() -> None:
    def gte(doc: dict[str, Any]) -> None:
        doc["body"] = {"sqlText": "app = :app AND score >= :minScore"}
        doc["parameters"][1]["operator"] = ">="

    with pytest.raises(ModelError) as raised:
        _catalog().create_segment("N1", _variant(SQL_SEGMENT, gte))
    assert raised.value.code == "schema_validation" and "operatorOverride" in str(raised.value)
    overridden = _variant(SQL_SEGMENT, lambda d: (gte(d), d["parameters"][1].update(operatorOverride=True)))
    stored = _catalog(require=True).create_segment("N1", overridden)
    assert encode_segment(stored)["parameters"][1] | {} == {
        "name": "minScore",
        "type": "number",
        "minimum": "0",
        "maximum": "1",
        "operator": ">=",
        "operatorOverride": True,
    }


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.pop("absence"),
        lambda d: d["parameters"][1].pop("operator"),
    ],
    ids=["no-absence", "no-operator"],
)
def test_the_requiring_catalog_refuses_a_segment_missing_either(change: Any) -> None:
    with pytest.raises(ModelError) as raised:
        _catalog(require=True).create_segment("N1", _variant(SQL_SEGMENT, change))
    assert raised.value.code == "schema_validation"


@pytest.mark.parametrize(
    "change",
    [lambda d: d.pop("absence"), lambda d: d["parameters"][1].pop("operator")],
    ids=["no-absence", "no-operator"],
)
def test_the_library_default_requires_segment_semantics(change: Any) -> None:
    """A bare Catalog(...) refuses an undeclared segment; opting out is explicit."""
    with pytest.raises(ModelError) as raised:
        _catalog(require=None).create_segment("N1", _variant(SQL_SEGMENT, change))
    assert raised.value.code == "schema_validation"


def test_without_the_requirement_undeclared_segments_still_register() -> None:
    plain = _variant(SQL_SEGMENT, lambda d: (d.pop("absence"), d["parameters"][1].pop("operator")))
    stored = _catalog().create_segment("N1", plain)
    assert "absence" not in encode_segment(stored)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(absence="zero"),
        lambda d: d["parameters"][1].update(operator="<>"),
        lambda d: d["parameters"][1].update(operatorOverride="yes"),
        lambda d: d["parameters"][0].update(operator=">"),
        lambda d: (d["parameters"][1].pop("operator"), d["parameters"][1].update(operatorOverride=True)),
    ],
    ids=[
        "unknown-absence",
        "unknown-operator",
        "non-boolean-override",
        "enum-operator-not-the-body-s",
        "override-without-an-operator",
    ],
)
def test_malformed_declarations_are_refused(change: Any) -> None:
    with pytest.raises(ModelError) as raised:
        _catalog().create_segment("N1", _variant(SQL_SEGMENT, change))
    assert raised.value.code == "schema_validation"
