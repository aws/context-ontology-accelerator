# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Migration detects conflicts and resolves datasets by identity and name while preserving unchanged records."""

from __future__ import annotations

import copy

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.fragment_reader import FragmentRecord, migrate_fragments
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

SPEC = {
    "member_key": "m.member_id",
    "filters": [{"column": "m.status", "op": "eq", "param": None, "value": "active"}],
    "dimensions": {"region": "m.region"},
    "measures": [{"name": "members", "agg": "count", "column": "m.member_id"}],
}


def _record(name: str, spec: dict, table: str = "members") -> FragmentRecord:
    return FragmentRecord(name, "S1", table, FragmentSpec.from_dict(copy.deepcopy(spec)))


def _catalog(table: str = "members", name: str = "members", region_column: str = "region") -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": name,
            "source": {"dataSourceId": "S1", "table": table},
            "primaryKey": ["member_id"],
            "fields": [
                {"name": "member_id", "datatype": "string"},
                {"name": "email", "datatype": "string"},
                {"name": "status", "datatype": "string"},
                {"name": "segment", "datatype": "string", "dimension": True},
                {"name": "region", "datatype": "string", "expr": {"column": region_column}, "dimension": True},
            ],
        },
    )
    return catalog


def _statuses(rows: list) -> set[tuple[str, str, str | None]]:
    return {(r.name, r.status, r.code) for r in rows}


@pytest.mark.parametrize("reverse", [False, True])
def test_same_table_different_member_key_in_one_batch_refused(reverse: bool) -> None:
    by_email = {**SPEC, "member_key": "m.email", "measures": []}
    records = [_record("a", SPEC), _record("b", by_email)]
    catalog = _catalog()
    before = catalog.store_digest()
    rows = migrate_fragments(catalog, "N1", list(reversed(records)) if reverse else records, principal="P")
    assert _statuses(rows) == {
        ("a", "refused", refusals.CONFLICTING_ENTITY),
        ("b", "refused", refusals.CONFLICTING_ENTITY),
    }
    assert catalog.store_digest() == before


def test_cross_batch_dimension_conflict_refused() -> None:
    catalog = _catalog()
    assert _statuses(migrate_fragments(catalog, "N1", [_record("a", SPEC)], principal="P")) == {("a", "migrated", None)}
    before = catalog.store_digest()
    remapped = {**SPEC, "dimensions": {"region": "m.segment"}}
    rows = migrate_fragments(catalog, "N1", [_record("b", remapped)], principal="P")
    assert _statuses(rows) == {("b", "refused", refusals.CONFLICTING_ENTITY)}
    assert catalog.store_digest() == before
    assert catalog.entities("N1")[0].dimensions == ("members.region",)


def test_stored_entity_with_another_key_refused() -> None:
    catalog = _catalog()
    catalog.create_entity(
        "N1", {"name": "by_email", "identity": {"kind": "SQL_KEY", "dataset": "members", "key": ["email"]}}
    )
    before = catalog.store_digest()
    rows = migrate_fragments(catalog, "N1", [_record("a", SPEC)], principal="P")
    assert _statuses(rows) == {("a", "refused", refusals.CONFLICTING_ENTITY)}
    assert catalog.store_digest() == before


def test_dataset_found_by_source_binding_not_by_name() -> None:
    catalog = _catalog(table="public.members", name="member_table")
    rows = migrate_fragments(catalog, "N1", [_record("a", SPEC, table="public.members")], principal="P")
    assert _statuses(rows) == {("a", "migrated", None)}
    entity = catalog.entities("N1")[0]
    assert entity.identity.dataset == "member_table"
    assert entity.dimensions == ("member_table.region",)


def test_dimension_names_are_kept() -> None:
    catalog = _catalog(region_column="segment_code")
    renamed = {**SPEC, "dimensions": {"region": "m.segment_code"}}
    rows = migrate_fragments(catalog, "N1", [_record("a", renamed)], principal="P")
    assert _statuses(rows) == {("a", "migrated", None)}
    assert catalog.entities("N1")[0].dimensions == ("members.region",)
    mismatch = {**SPEC, "dimensions": {"area": "m.segment"}}
    rows = migrate_fragments(_catalog(), "N1", [_record("b", mismatch)], principal="P")
    assert _statuses(rows) == {("b", "needs_author", "dimension_name_mismatch")}


def test_rerun_reports_unchanged() -> None:
    catalog = _catalog()
    migrate_fragments(catalog, "N1", [_record("a", SPEC)], principal="P")
    before = catalog.store_digest()
    rows = migrate_fragments(catalog, "N1", [_record("a", SPEC)], principal="P")
    assert _statuses(rows) == {("a", "unchanged", None)}
    assert catalog.store_digest() == before


def _joined_catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "members",
            "source": {"dataSourceId": "S1", "table": "members"},
            "primaryKey": ["member_id"],
            "fields": [
                {"name": "member_id", "datatype": "string"},
                {"name": "cust", "datatype": "string"},
                {"name": "status", "datatype": "string"},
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
            "name": "m2c",
            "from": "members",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["cust"],
            "toColumns": ["cust"],
        },
    )
    return catalog


JOINED = {
    "member_key": "m.member_id",
    "joins": [
        {
            "table": "customers",
            "alias": "c",
            "on": [{"left": "c.cust", "right": "m.cust"}],
            "relationship": "many_to_one",
        }
    ],
    "filters": [{"column": "m.status", "op": "eq", "param": None, "value": "a"}],
    "dimensions": {"region": "c.cust_region"},
}


def test_rerun_of_a_joined_dimension_is_unchanged_not_conflicting() -> None:
    catalog = _joined_catalog()
    first = migrate_fragments(catalog, "N1", [_record("r", JOINED)], principal="P")
    assert _statuses(first) == {("r", "migrated", None)}
    assert catalog.entities("N1")[0].dimensions == ("customers.region",)
    before = catalog.store_digest()
    again = migrate_fragments(catalog, "N1", [_record("r", JOINED)], principal="P")
    assert _statuses(again) == {("r", "unchanged", None)}
    assert catalog.store_digest() == before
    remapped = {**JOINED, "dimensions": {"region": "c.other_region"}}
    clash = migrate_fragments(catalog, "N1", [_record("s", remapped)], principal="P")
    assert _statuses(clash) == {("s", "refused", refusals.CONFLICTING_ENTITY)}
