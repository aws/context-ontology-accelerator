# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Admission of a parameter and a time declaration, and reuse of an object by its id."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

TIME = {"isTime": True, "grains": ["MONTH"], "defaultGrain": "MONTH"}


def _catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    for name, fields in {
        "orders": [
            {"name": "order_id", "datatype": "string"},
            {"name": "customer_id", "datatype": "string"},
            {"name": "amount", "datatype": "decimal"},
            {"name": "status", "datatype": "string", "dimension": True},
        ],
        "customers": [{"name": "customer_id", "datatype": "string"}, {"name": "is_test", "datatype": "boolean"}],
        "interests": [
            {"name": "interest_id", "datatype": "string"},
            {"name": "customer_id", "datatype": "string"},
            {"name": "score", "datatype": "decimal"},
            {"name": "status", "datatype": "string"},
        ],
        "reach_events": [
            {"name": "event_id", "datatype": "string"},
            {"name": "campaign", "datatype": "string", "dimension": True},
            {"name": "seen_at", "datatype": "dateTime", "dimension": TIME},
        ],
    }.items():
        catalog.create_dataset(
            "N1",
            {
                "name": name,
                "source": {"dataSourceId": "S1", "table": name},
                "primaryKey": [fields[0]["name"]],
                "fields": fields,
            },
        )
    catalog.create_dataset(
        "N1",
        {
            "name": "members",
            "source": {"dataSourceId": "G1", "graphClass": "https://example.test/Member"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    catalog.create_entity(
        "N1",
        {
            "name": "member",
            "identity": {"kind": "RDF_IRI", "class": "https://example.test/Member", "memberVariable": "member"},
        },
    )
    return catalog


def _refused(write: object) -> str:
    with pytest.raises(refusals.ModelError) as caught:
        write()  # type: ignore[operator]
    return caught.value.code


def test_a_sql_text_body_with_a_subquery_is_unsupported_syntax() -> None:
    catalog = _catalog()
    doc = {
        "name": "above_average",
        "scope": {"dataset": "interests"},
        "body": {"sqlText": "score >= (SELECT AVG(score) FROM interests)"},
    }
    assert _refused(lambda: catalog.create_segment("N1", doc)) == refusals.UNSUPPORTED_SYNTAX
    assert catalog.segment_ids("N1") == []


def test_a_sql_text_body_is_admitted_as_its_typed_tree() -> None:
    catalog = _catalog()
    text = {"name": "active", "scope": {"dataset": "interests"}, "body": {"sqlText": "status = 'active'"}}
    tree = {"name": "active2", "scope": {"dataset": "interests"}, "body": {"sql": {"predicate": "status = 'active'"}}}
    assert catalog.create_segment("N1", text).body == catalog.create_segment("N1", tree).body


def test_a_sparql_string_body_with_a_subselect_is_unsupported_syntax() -> None:
    catalog = _catalog()
    entity = catalog.entity_ids("N1")[0]
    text = "?member <https://example.test/affinity> ?a . { SELECT ?a WHERE { ?a <https://example.test/score> ?s } }"
    doc = {"name": "subselect", "scope": {"entityId": entity}, "body": {"sparql": text}}
    assert _refused(lambda: catalog.create_segment("N1", doc)) == refusals.UNSUPPORTED_SYNTAX


def test_a_sparql_string_body_is_admitted_as_its_typed_tree() -> None:
    catalog = _catalog()
    entity = catalog.entity_ids("N1")[0]
    text = "?member <https://example.test/affinity> ?a"
    plain = catalog.create_segment(
        "N1", {"name": "with_affinity", "scope": {"entityId": entity}, "body": {"sparql": text}}
    )
    explicit = catalog.create_segment(
        "N1",
        {
            "name": "with_affinity2",
            "scope": {"entityId": entity},
            "body": {"sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": text}},
        },
    )
    assert plain.body == explicit.body


def test_an_unreachable_time_field_is_schema_validation() -> None:
    catalog = _catalog()
    doc = {
        "name": "late",
        "dataset": "orders",
        "measure": {"agg": "SUM", "field": "orders.amount"},
        "timeDimension": "reach_events.seen_at",
    }
    assert _refused(lambda: catalog.create_metric("N1", doc, "P")) == refusals.SCHEMA_VALIDATION


def test_an_unreachable_allowed_dimension_stays_unreachable_dimension() -> None:
    catalog = _catalog()
    doc = {
        "name": "by_campaign",
        "dataset": "orders",
        "measure": {"agg": "SUM", "field": "orders.amount"},
        "allowedDimensions": ["reach_events.campaign"],
    }
    assert _refused(lambda: catalog.create_metric("N1", doc, "P")) == refusals.UNREACHABLE_DIMENSION
