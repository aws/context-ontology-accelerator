# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The dual reader for stored fragmentSpec records, and their explicit migration."""

from __future__ import annotations

import copy
import json

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.fragment_reader import (
    FragmentRecord,
    join_split,
    member_space_conflicts,
    migrate_fragments,
    split_fragment,
)
from coa_common.governed_model.metrics import AggMeasure
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

AFFINITY = {
    "member_key": "m.member_id",
    "joins": [
        {
            "table": "affinities",
            "alias": "a",
            "on": [{"left": "a.member_id", "right": "m.member_id"}],
            "relationship": "one_to_many",
        }
    ],
    "filters": [
        {"column": "a.topic", "op": "eq", "param": "topic", "value": None},
        {"column": "a.score", "op": "gte", "param": "threshold", "value": None},
    ],
    "parameters": [
        {
            "name": "topic",
            "type": "entity",
            "default": None,
            "minimum": None,
            "maximum": None,
            "allowed_values": [],
            "entity_class": "topic",
        },
        {
            "name": "threshold",
            "type": "number",
            "default": "0.5",
            "minimum": 0,
            "maximum": 1,
            "allowed_values": [],
            "entity_class": "",
        },
    ],
    "presets": {"fanatics": {"threshold": "0.8"}},
    "dimensions": {"region": "m.region"},
    "subject": ["members"],
    "numeric": [],
    "measures": [{"name": "members", "agg": "count", "column": "m.member_id"}],
}
ORDERS_SPEC = {
    "member_key": "m.member_id",
    "joins": [
        {
            "table": "orders",
            "alias": "o",
            "on": [{"left": "o.member_id", "right": "m.member_id"}],
            "relationship": "many_to_one",
        }
    ],
    "filters": [{"column": "o.status", "op": "eq", "param": None, "value": "completed"}],
    "measures": [
        {"name": "members", "agg": "count", "column": "m.member_id"},
        {"name": "spend", "agg": "sum", "column": "o.amount"},
    ],
}


def _record(name: str, spec: dict, source_table: str = "members", data_source_id: str = "S1") -> FragmentRecord:
    return FragmentRecord(name, data_source_id, source_table, FragmentSpec.from_dict(copy.deepcopy(spec)))


def _catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    fields = [{"name": n, "datatype": "string"} for n in ("member_id", "topic")]
    catalog.create_dataset(
        "N1",
        {
            "name": "members",
            "source": {"dataSourceId": "S1", "table": "members"},
            "primaryKey": ["member_id"],
            "fields": [*fields, {"name": "region", "datatype": "string", "dimension": True}],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["member_id"],
            "fields": [
                {"name": "member_id", "datatype": "string"},
                {"name": "status", "datatype": "string"},
                {"name": "amount", "datatype": "decimal"},
            ],
        },
    )
    return catalog


def test_fragment_spec_split_fields() -> None:
    split = split_fragment(_record("affinity", AFFINITY))
    assert split.entity.dataset == "members"
    assert split.entity.member_key == "m.member_id"
    assert split.entity.dimensions == (("region", "m.region"),)
    assert split.entity.subject == ("members",)
    assert [j.table for j in split.segment.joins] == ["affinities"]
    assert [f.column for f in split.segment.filters] == ["a.topic", "a.score"]
    assert [p.name for p in split.segment.parameters] == ["topic", "threshold"]
    assert split.segment.presets == {"fanatics": {"threshold": "0.8"}}
    assert [m.measure.name for m in split.metrics] == ["members"]


@pytest.mark.parametrize("spec", [AFFINITY, ORDERS_SPEC, {"member_key": "m.id"}])
def test_split_then_join_is_lossless(spec: dict) -> None:
    record = _record("x", spec)
    assert join_split(split_fragment(record)) == record.spec


def test_a_fragment_count_measure_migrates_to_member_count() -> None:
    split = split_fragment(_record("orders_members", ORDERS_SPEC))
    count, spend = split.metrics
    assert count.member_count
    assert count.target == AggMeasure("COUNT_DISTINCT", "members.member_id")
    assert not spend.member_count
    assert spend.target == AggMeasure("SUM", "orders.amount")


def test_fragment_join_migration_declared_only() -> None:
    catalog = _catalog()
    rows = migrate_fragments(catalog, "N1", [_record("completed", ORDERS_SPEC)], principal="P")
    assert [(r.name, r.status) for r in rows] == [("completed", "migrated")]
    rel = catalog.relationships("N1")
    assert [(r.from_dataset, r.to_dataset, r.cardinality) for r in rel] == [("members", "orders", "MANY_TO_ONE")]
    assert {m.name for m in catalog.metrics("N1")} == {"completed_members", "completed_spend"}
    undeclared = copy.deepcopy(ORDERS_SPEC)
    undeclared["joins"][0]["relationship"] = "one_to_many"
    fresh = _catalog()
    before = fresh.store_digest()
    rows = migrate_fragments(fresh, "N1", [_record("completed", undeclared)], principal="P")
    assert (rows[0].status, rows[0].code) == ("needs_author", "undeclared_cardinality")
    assert fresh.store_digest() == before


def test_member_space_conflict_order_independent() -> None:
    alt = copy.deepcopy(AFFINITY)
    alt["dimensions"] = {"region": "m.segment"}
    pair = [_record("affinity", AFFINITY), _record("affinity_alt", alt)]
    for records in (pair, list(reversed(pair))):
        conflicts = member_space_conflicts(records)
        assert set(conflicts) == {"affinity", "affinity_alt"}
        catalog = _catalog()
        rows = migrate_fragments(catalog, "N1", records, principal="P")
        assert {(r.name, r.status, r.code) for r in rows} == {
            ("affinity", "refused", refusals.CONFLICTING_ENTITY),
            ("affinity_alt", "refused", refusals.CONFLICTING_ENTITY),
        }
        assert catalog.entities("N1") == []


def test_other_sources_do_not_conflict() -> None:
    other = _record("affinity_other", AFFINITY, data_source_id="S2")
    assert member_space_conflicts([_record("affinity", AFFINITY), other]) == {}


def test_migration_reports_needs_author_and_never_rewrites_input() -> None:
    record = _record("affinity", AFFINITY)
    frozen = json.dumps(record.spec.to_dict(), sort_keys=True, default=str)
    rows = migrate_fragments(_catalog(), "N1", [record], principal="P")
    assert rows[0].status == "needs_author"
    assert json.dumps(record.spec.to_dict(), sort_keys=True, default=str) == frozen
