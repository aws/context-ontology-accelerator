# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Record validation regressions: typed parameters, bound variables, dialects, corrupt records."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.bodies import decode_body
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.segments import decode_segment
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

ORDERS = {
    "name": "orders",
    "source": {"dataSourceId": "S1", "table": "orders"},
    "primaryKey": ["order_id"],
    "fields": [{"name": "order_id", "datatype": "string"}, {"name": "status", "datatype": "string"}],
}
GRAPH = {
    "name": "members",
    "source": {"dataSourceId": "G1", "graphClass": "https://example.test/Member"},
    "primaryKey": ["member"],
    "fields": [{"name": "member", "datatype": "iri"}],
}


def _catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    return catalog


def _code(call: object) -> str:
    with pytest.raises(refusals.ModelError) as caught:
        call()  # type: ignore[operator]
    return caught.value.code


def test_entity_parameter_without_entity_class_is_typed() -> None:
    doc = {
        "name": "s",
        "scope": {"dataset": "orders"},
        "parameters": [{"name": "topic", "type": "entity"}],
        "body": {"sql": {"predicate": "status = :topic"}},
    }
    assert _code(lambda: decode_segment(doc, "id")) == refusals.SCHEMA_VALIDATION


def test_filter_value_variables_must_be_bound() -> None:
    body = {
        "sparql": {
            "languageVersion": "1.1",
            "memberVariable": "m",
            "pattern": [{"s": {"var": "m"}, "p": "https://example.test/score", "o": {"var": "v"}}],
            "filters": [{"var": "v", "op": "GT", "value": {"var": "nowhere"}}],
        }
    }
    assert _code(lambda: decode_body(body)) == "unbound_variable"


@pytest.mark.parametrize(("language", "dialect"), [("sql", "ORACLE-ish"), ("sql", ""), ("sparql", "1.0")])
def test_unknown_dialect_or_version_refused(language: str, dialect: str) -> None:
    assert (
        _code(lambda: Catalog(require_segment_semantics=False).register_source("N1", Source("X", language, dialect)))
        == refusals.UNSUPPORTED_KIND
    )


def test_dataset_form_must_match_source_language() -> None:
    catalog = _catalog()
    table_on_graph = {**ORDERS, "source": {"dataSourceId": "G1", "table": "orders"}}
    class_on_sql = {**GRAPH, "source": {"dataSourceId": "S1", "graphClass": "https://example.test/Member"}}
    assert _code(lambda: catalog.create_dataset("N1", table_on_graph)) == refusals.SCHEMA_VALIDATION
    assert _code(lambda: catalog.create_dataset("N1", class_on_sql)) == refusals.SCHEMA_VALIDATION


def test_body_dialect_must_be_the_source_dialect() -> None:
    catalog = _catalog()
    catalog.create_dataset("N1", ORDERS)
    doc = {
        "name": "s",
        "scope": {"dataset": "orders"},
        "body": {"sql": {"predicate": "status = 'a'", "dialect": "TRINO"}},
    }
    assert _code(lambda: catalog.create_segment("N1", doc)) == refusals.SCHEMA_VALIDATION
    ok = catalog.create_segment("N1", {**doc, "body": {"sql": {"predicate": "status = 'a'", "dialect": "POSTGRESQL"}}})
    assert ok.name == "s"


def test_corrupt_record_blocks_uniqueness_and_dependency_checks() -> None:
    catalog = _catalog()
    catalog.create_dataset("N1", ORDERS)
    catalog.load_raw("N1", "entity", "corrupt", '{"formatVersion": 1, "kind": "entity", "revision": 1, "document": {}}')
    entity = {"name": "order", "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["order_id"]}}
    assert _code(lambda: catalog.create_entity("N1", entity)) == refusals.CORRUPT_RECORD
    catalog.load_raw(
        "N1", "segment", "corrupt_seg", '{"formatVersion": 1, "kind": "segment", "revision": 1, "document": 7}'
    )
    code = _code(lambda: catalog.delete("N1", "dataset", "orders"))
    assert code == refusals.IN_USE
    assert catalog.get_dataset("N1", "orders").name == "orders"
