# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regressions in compiler dimensions, matching hints, subset dimensions, empty predicates."""

from __future__ import annotations

import copy
import json

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.fragment_compile import compile_fragment
from coa_common.governed_model.fragment_reader import FragmentRecord, migrate_fragments
from coa_common.governed_model.legacy import export_namespace, import_namespace
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit


def _members(region_column: str | None) -> dict:
    fields = [
        {"name": "member_id", "datatype": "string"},
        {"name": "cust", "datatype": "string"},
        {"name": "status", "datatype": "string"},
        {"name": "segment", "datatype": "string", "dimension": True},
    ]
    if region_column is not None:
        fields.append({"name": "region", "datatype": "string", "expr": {"column": region_column}, "dimension": True})
    return {
        "name": "members",
        "source": {"dataSourceId": "S1", "table": "members"},
        "primaryKey": ["member_id"],
        "fields": fields,
    }


def _catalog(region_column: str | None = "home_region") -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    catalog.create_dataset("N1", _members(region_column))
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["cust"],
            "fields": [
                {"name": "cust", "datatype": "string"},
                {"name": "region", "datatype": "string", "dimension": True},
                {"name": "country", "datatype": "string"},
            ],
        },
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "members_to_customers",
            "from": "members",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["cust"],
            "toColumns": ["cust"],
        },
    )
    return catalog


def _segment(catalog: Catalog, dimensions: list[str]) -> str:
    entity = catalog.create_entity(
        "N1",
        {
            "name": "member",
            "dimensions": dimensions,
            "identity": {"kind": "SQL_KEY", "dataset": "members", "key": ["member_id"]},
        },
    )
    return catalog.create_segment(
        "N1",
        {
            "name": "active",
            "scope": {"entityId": entity.entity_id},
            "body": {"sql": {"predicate": "status = 'active'"}},
        },
    ).segment_id


@pytest.mark.parametrize("region_column", ["home_region", None])
def test_compiled_dimension_on_a_related_dataset_joins_through_the_relationship(region_column: str | None) -> None:
    catalog = _catalog(region_column)
    _, spec = compile_fragment(catalog, "N1", _segment(catalog, ["customers.region"]))
    assert spec.dimensions == {"region": "d1.region"}
    join = spec.dimension_joins["region"]
    assert (join.table, join.alias, join.relationship) == ("customers", "d1", "many_to_one")
    assert [(o.left, o.right) for o in join.on] == [("d1.cust", "m.cust")]


def test_compiled_base_dimension_stays_on_the_base() -> None:
    catalog = _catalog()
    _, spec = compile_fragment(catalog, "N1", _segment(catalog, ["members.segment"]))
    assert spec.dimensions == {"segment": "m.segment"} and spec.dimension_joins == {}


def test_compile_refuses_composite_keys_and_ambiguous_relationships() -> None:
    catalog = _catalog()
    catalog.create_dataset(
        "N1",
        {
            "name": "visits",
            "source": {"dataSourceId": "S1", "table": "visits"},
            "primaryKey": ["member_id", "day"],
            "fields": [
                {"name": "member_id", "datatype": "string"},
                {"name": "day", "datatype": "date"},
                {"name": "status", "datatype": "string"},
            ],
        },
    )
    entity = catalog.create_entity(
        "N1", {"name": "visit", "identity": {"kind": "SQL_KEY", "dataset": "visits", "key": ["member_id", "day"]}}
    )
    seg = catalog.create_segment(
        "N1", {"name": "v", "scope": {"entityId": entity.entity_id}, "body": {"sql": {"predicate": "status = 'a'"}}}
    )
    with pytest.raises(refusals.ModelError) as caught:
        compile_fragment(catalog, "N1", seg.segment_id)
    assert caught.value.code == refusals.SCHEMA_VALIDATION


SPEC = {"member_key": "m.member_id", "filters": [{"column": "m.status", "op": "eq", "param": None, "value": "a"}]}


def _record(name: str, **spec: object) -> FragmentRecord:
    return FragmentRecord(name, "S1", "members", FragmentSpec.from_dict({**copy.deepcopy(SPEC), **spec}))


def _statuses(rows: list) -> set:
    return {(r.name, r.status, r.code) for r in rows}


def test_differing_matching_hints_refuse_in_a_batch_and_across_batches() -> None:
    rows = migrate_fragments(
        _catalog("region"),
        "N1",
        [_record("a", subject=["subscribers"]), _record("b", subject=["fans"], numeric=["segment"])],
        "P",
    )
    assert _statuses(rows) == {
        ("a", "refused", refusals.CONFLICTING_ENTITY),
        ("b", "refused", refusals.CONFLICTING_ENTITY),
    }
    catalog = _catalog("region")
    migrate_fragments(catalog, "N1", [_record("a", subject=["subscribers"])], "P")
    rows = migrate_fragments(catalog, "N1", [_record("b", subject=["fans"])], "P")
    assert _statuses(rows) == {("b", "refused", refusals.CONFLICTING_ENTITY)}


@pytest.mark.parametrize(("small", "large"), [("a", "b"), ("b", "a")])
def test_subset_dimensions_migrate_regardless_of_names(small: str, large: str) -> None:
    catalog = _catalog("region")
    records = [
        _record(small, dimensions={"region": "m.region"}),
        _record(large, dimensions={"region": "m.region", "segment": "m.segment"}),
    ]
    rows = migrate_fragments(catalog, "N1", records, "P")
    assert _statuses(rows) == {(small, "migrated", None), (large, "migrated", None)}
    assert set(catalog.entities("N1")[0].dimensions) == {"members.region", "members.segment"}


def test_create_segment_refuses_an_empty_predicate_and_migration_reports_it() -> None:
    catalog = _catalog()
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_segment(
            "N1", {"name": "everyone", "scope": {"dataset": "members"}, "body": {"sql": {"predicate": {"all": []}}}}
        )
    assert caught.value.code == refusals.SCHEMA_VALIDATION
    rows = migrate_fragments(
        _catalog(),
        "N1",
        [FragmentRecord("all", "S1", "members", FragmentSpec.from_dict({"member_key": "m.member_id"}))],
        "P",
    )
    assert _statuses(rows) == {("all", "needs_author", "empty_predicate")}


def test_writers_after_update_import_and_migration_emit_no_fragment_spec() -> None:
    catalog = _catalog("region")
    migrate_fragments(catalog, "N1", [_record("a", dimensions={"region": "m.region"})], "P")
    legacy = catalog.create_metric(
        "N1",
        {
            "name": "legacy",
            "measure": {
                "sqlStatement": {"dialects": {"TRINO": "SELECT 1"}, "sourceTable": "members", "dataSourceId": "S1"}
            },
        },
        "P",
    )
    catalog.update(
        "N1",
        "metric",
        legacy.metric_id,
        {
            "name": "legacy",
            "description": "x",
            "measure": {
                "sqlStatement": {"dialects": {"TRINO": "SELECT 2"}, "sourceTable": "members", "dataSourceId": "S1"}
            },
        },
        1,
        "Q",
    )
    target = Catalog(require_segment_semantics=False)
    target.register_source("N1", Source("S1", "sql", "TRINO"))
    import_namespace(target, "N1", export_namespace(catalog, "N1"), "R")
    for store in (catalog, target):
        for kind, key in store.record_keys("N1"):
            envelope = json.loads(store.raw("N1", kind, key))
            text = json.dumps(envelope)
            assert "fragmentSpec" not in text and "member_key" not in text
            assert ("legacy" in envelope) == (kind == "metric" and key == legacy.metric_id)
    assert json.loads(target.raw("N1", "metric", legacy.metric_id))["legacy"]["expressionDialects"] == [
        {"dialect": "TRINO", "expression": "SELECT 2"}
    ]
