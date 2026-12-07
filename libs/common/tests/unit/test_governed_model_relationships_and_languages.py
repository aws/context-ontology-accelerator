# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regressions for relationships between datasets, demoted relationships, and query-language rules."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.bodies import SparqlBody, decode_body
from coa_common.governed_model.catalog import Catalog, ProbeResult
from coa_common.governed_model.fragment_compile import compile_fragment
from coa_common.governed_model.languages import LanguageSpec, registered
from coa_common.governed_model.sources import Capabilities, Source
from coa_common.governed_model.sparql_text import parse_sparql, render_sparql

pytestmark = pytest.mark.unit
S = "https://example.test/"


def _catalog(probe: object = None) -> Catalog:
    catalog = (
        Catalog(relationship_probe=probe, require_segment_semantics=False)
        if probe is not None
        else Catalog(require_segment_semantics=False)
    )
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "cust", "datatype": "string"},
                {"name": "status", "datatype": "string"},
                {"name": "region", "datatype": "string", "expr": {"column": "ship_region"}, "dimension": True},
            ],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["cust"],
            "fields": [
                {"name": "cust", "datatype": "string"},
                {"name": "region", "datatype": "string", "expr": {"column": "cust_region"}, "dimension": True},
            ],
        },
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "orders_to_customers",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["cust"],
            "toColumns": ["cust"],
        },
    )
    return catalog


def _compile(catalog: Catalog, dims: list[str]) -> object:
    entity = catalog.create_entity(
        "N1",
        {
            "name": "order",
            "dimensions": dims,
            "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["order_id"]},
        },
    )
    seg = catalog.create_segment(
        "N1", {"name": "s", "scope": {"entityId": entity.entity_id}, "body": {"sql": {"predicate": "status = 'a'"}}}
    )
    return compile_fragment(catalog, "N1", seg.segment_id)


@pytest.mark.parametrize("dims", [["orders.region", "customers.region"], ["customers.region", "orders.region"]])
def test_same_named_dimensions_from_two_datasets_refuse_in_either_order(dims: list[str]) -> None:
    with pytest.raises(refusals.ModelError) as caught:
        _compile(_catalog(), dims)
    assert caught.value.code == refusals.SCHEMA_VALIDATION
    assert "region" in caught.value.message


def test_two_relationships_between_base_and_scope_refuse() -> None:
    catalog = _catalog()
    catalog.create_relationship(
        "N1",
        {
            "name": "orders_to_customers_2",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["cust"],
            "toColumns": ["cust"],
        },
    )
    seg = catalog.create_segment(
        "N1", {"name": "c", "scope": {"dataset": "customers"}, "body": {"sql": {"predicate": "region = 'w'"}}}
    )
    catalog.create_entity(
        "N1", {"name": "order", "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["order_id"]}}
    )
    with pytest.raises(refusals.ModelError) as caught:
        compile_fragment(catalog, "N1", seg.segment_id)
    assert caught.value.code == refusals.SCHEMA_VALIDATION


def _demoting(catalog: object, namespace: str, relationship: object) -> ProbeResult:
    return ProbeResult(demoted=True, warnings=("duplicate keys",))


def test_demoted_relationship_is_not_a_many_to_one_step() -> None:
    catalog = _catalog(_demoting)
    assert catalog.reachable_datasets("N1", "orders") == {"orders"}
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_entity(
            "N1",
            {
                "name": "order",
                "dimensions": ["customers.region"],
                "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["order_id"]},
            },
        )
    assert caught.value.code == refusals.UNREACHABLE_DIMENSION


def test_scope_join_over_a_demoted_relationship_compiles_as_one_to_many() -> None:
    catalog = _catalog(_demoting)
    catalog.create_entity(
        "N1", {"name": "order", "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["order_id"]}}
    )
    seg = catalog.create_segment(
        "N1", {"name": "c", "scope": {"dataset": "customers"}, "body": {"sql": {"predicate": "region = 'w'"}}}
    )
    _, spec = compile_fragment(catalog, "N1", seg.segment_id)
    assert spec.joins[0].relationship == "one_to_many"


def test_probe_failures_and_non_boolean_demotion_are_typed() -> None:
    def broken(catalog: object, namespace: str, relationship: object) -> ProbeResult:
        raise RuntimeError("engine down")

    def sloppy(catalog: object, namespace: str, relationship: object) -> ProbeResult:
        return ProbeResult(demoted="no", warnings=())  # type: ignore[arg-type]

    for probe in (broken, sloppy):
        with pytest.raises(refusals.ModelError) as caught:
            _catalog(probe)
        assert caught.value.code == "registration_probe_failed"


def test_a_built_in_language_cannot_be_replaced() -> None:
    spec = LanguageSpec(
        "sql", frozenset({"X"}), "table", Capabilities((), (), False, (), 1), object, lambda v: v, lambda b: {}
    )
    with pytest.raises(refusals.ModelError) as caught, registered(spec):
        pass
    assert caught.value.code == refusals.DUPLICATE_NAME
    Catalog(require_segment_semantics=False).register_source("N1", Source("S1", "sql", "TRINO"))


@pytest.mark.parametrize("text", [f"?m <{S}p> ?x ?x <{S}q> ?y", f'?m <{S}p> "a\rb"', f'?m <{S}p> "a\x00b"'])
def test_sparql_text_needs_separators_and_no_raw_control_characters(text: str) -> None:
    with pytest.raises(refusals.ModelError) as caught:
        parse_sparql(text, "m", set())
    assert caught.value.code == refusals.UNSUPPORTED_SYNTAX


@pytest.mark.parametrize("tag", ["EN", "", "en_GB"])
def test_language_tags_are_lowercase_and_non_empty_in_stored_trees(tag: str) -> None:
    tree = {
        "sparql": {
            "languageVersion": "1.1",
            "memberVariable": "m",
            "pattern": [{"s": {"var": "m"}, "p": f"{S}p", "o": {"literal": "x", "datatype": f"urn:coa:lang:{tag}"}}],
        }
    }
    with pytest.raises(refusals.ModelError) as caught:
        decode_body(tree)
    assert caught.value.code == refusals.SCHEMA_VALIDATION


def test_language_tag_text_round_trip_is_canonical() -> None:
    body = decode_body({"sparql": parse_sparql(f'?m <{S}p> "x"@EN-gb', "m", set())})
    assert isinstance(body, SparqlBody)
    assert body.pattern[0].o.datatype == "urn:coa:lang:en-gb"
    assert decode_body({"sparql": parse_sparql(render_sparql(body), "m", set())}) == body
