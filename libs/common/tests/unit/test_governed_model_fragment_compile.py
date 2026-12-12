# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve from governed objects: migration author inputs; compiling objects to a FragmentSpec."""

from __future__ import annotations

import copy
from dataclasses import replace
from decimal import Decimal

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.fragment_compile import _join, compile_fragment
from coa_common.governed_model.fragment_reader import FragmentRecord, migrate_fragments
from coa_common.governed_model.refusals import UNSUPPORTED_CAPABILITY, ModelError
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

TOPIC_IRI = "urn:coa:entity-class:topic"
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
}
AFFINITIES_TO_MEMBERS = {
    "name": "affinities_to_members",
    "from": "affinities",
    "to": "members",
    "cardinality": "MANY_TO_ONE",
    "fromColumns": ["member_id"],
    "toColumns": ["member_id"],
}


def _catalog(relationship: dict | None = AFFINITIES_TO_MEMBERS) -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    catalog.create_dataset(
        "N1",
        {
            "name": "members",
            "source": {"dataSourceId": "S1", "table": "members"},
            "primaryKey": ["member_id"],
            "fields": [{"name": n, "datatype": "string"} for n in ("member_id", "region", "segment")],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "affinities",
            "source": {"dataSourceId": "S1", "table": "affinities"},
            "primaryKey": ["affinity_id"],
            "fields": [
                {"name": "affinity_id", "datatype": "string"},
                {"name": "member_id", "datatype": "string"},
                {"name": "topic", "datatype": "string"},
                {"name": "score", "datatype": "decimal"},
                {"name": "evidence", "datatype": "string"},
            ],
        },
    )
    if relationship is not None:
        catalog.create_relationship("N1", relationship)
    return catalog


def _record() -> FragmentRecord:
    return FragmentRecord("affinity", "S1", "members", FragmentSpec.from_dict(copy.deepcopy(AFFINITY)))


def test_author_declared_relationship_resolves_an_undeclared_join() -> None:
    catalog = _catalog()
    rows = migrate_fragments(catalog, "N1", [_record()], principal="P", class_iris={"topic": TOPIC_IRI})
    assert [(r.status, r.code) for r in rows] == [("migrated", None)]
    assert catalog.relationship_names("N1") == ["affinities_to_members"]
    segment = catalog.segments("N1")[0]
    assert segment.scope.dataset == "affinities"
    assert segment.parameters[0].entity_class == TOPIC_IRI


def test_relationship_on_other_columns_does_not_resolve_the_join() -> None:
    other = {**AFFINITIES_TO_MEMBERS, "fromColumns": ["affinity_id"]}
    rows = migrate_fragments(_catalog(other), "N1", [_record()], principal="P", class_iris={"topic": TOPIC_IRI})
    assert [(r.status, r.code) for r in rows] == [("needs_author", "undeclared_cardinality")]


def test_entity_class_without_an_authored_iri_still_needs_author() -> None:
    rows = migrate_fragments(_catalog(), "N1", [_record()], principal="P")
    assert [(r.status, r.code) for r in rows] == [("needs_author", "entity_class_not_iri")]


def test_compile_governed_objects_to_a_fragment_spec() -> None:
    catalog = _catalog()
    migrate_fragments(catalog, "N1", [_record()], principal="P", class_iris={"topic": TOPIC_IRI})
    segment = catalog.segments("N1")[0]
    source_table, spec = compile_fragment(catalog, "N1", segment.segment_id, class_names={TOPIC_IRI: "topic"})
    assert source_table == "members"
    assert spec.member_key == "m.member_id"
    assert [(j.table, j.relationship, [(o.left, o.right) for o in j.on]) for j in spec.joins] == [
        ("affinities", "one_to_many", [("t1.member_id", "m.member_id")])
    ]
    assert [(f.column, f.op, f.param) for f in spec.filters] == [
        ("t1.topic", "eq", "topic"),
        ("t1.score", "gte", "threshold"),
    ]
    assert [(p.name, p.type, p.entity_class) for p in spec.parameters] == [
        ("topic", "entity", "topic"),
        ("threshold", "number", ""),
    ]
    threshold = spec.parameters[1]
    assert (Decimal(str(threshold.default)), Decimal(str(threshold.minimum)), Decimal(str(threshold.maximum))) == (
        Decimal("0.5"),
        Decimal("0"),
        Decimal("1"),
    )
    assert {k: {n: Decimal(str(v)) for n, v in b.items()} for k, b in spec.presets.items()} == {
        "fanatics": {"threshold": Decimal("0.8")}
    }


BY_REGION = {
    "member_key": "m.region",
    "filters": [{"column": "m.segment", "op": "eq", "param": "segment", "value": None}],
    "parameters": [
        {
            "name": "segment",
            "type": "enum",
            "default": None,
            "minimum": None,
            "maximum": None,
            "allowed_values": ["fan", "casual"],
            "entity_class": "",
        }
    ],
}


def _two_datasets_on_members() -> Catalog:
    catalog = _catalog()
    catalog.create_dataset(
        "N1",
        {
            "name": "member_regions",
            "source": {"dataSourceId": "S1", "table": "members"},
            "primaryKey": ["region"],
            "fields": [{"name": n, "datatype": "string"} for n in ("region", "segment")],
        },
    )
    return catalog


def test_author_maps_records_to_datasets_on_one_table() -> None:
    by_region = FragmentRecord("segment_by_region", "S1", "members", FragmentSpec.from_dict(copy.deepcopy(BY_REGION)))
    records = [_record(), by_region]
    mapping = {"affinity": "members", "segment_by_region": "member_regions"}
    catalog = _two_datasets_on_members()
    rows = migrate_fragments(
        catalog, "N1", records, principal="P", class_iris={"topic": TOPIC_IRI}, dataset_for=mapping
    )
    assert sorted((r.name, r.status) for r in rows) == [("affinity", "migrated"), ("segment_by_region", "migrated")]
    by_dataset = {e.identity.dataset: e.identity.key for e in catalog.entities("N1")}
    assert by_dataset == {"members": ("member_id",), "member_regions": ("region",)}
    segment = next(s for s in catalog.segments("N1") if s.name == "segment_by_region")
    assert compile_fragment(catalog, "N1", segment.segment_id)[1].member_key == "m.region"


def test_a_table_two_datasets_bind_needs_an_author_mapping() -> None:
    rows = migrate_fragments(
        _two_datasets_on_members(), "N1", [_record()], principal="P", class_iris={"topic": TOPIC_IRI}, dataset_for={}
    )
    assert [(r.status, r.code) for r in rows] == [("needs_author", "ambiguous_dataset")]


def _filtered_metric(catalog: Catalog, agg: str) -> str:
    """A governed metric filtered on the migrated segment; the segment compiles with it as a measure."""
    migrate_fragments(catalog, "N1", [_record()], principal="P", class_iris={"topic": TOPIC_IRI})
    segment = catalog.segments("N1")[0]
    measure = {"agg": agg, "field": "affinities.score" if agg != "COUNT_DISTINCT" else "affinities.affinity_id"}
    catalog.create_metric(
        "N1",
        {
            "name": f"fans_{agg.lower()}",
            "dataset": "affinities",
            "measure": measure,
            "filters": [{"segment": segment.segment_id, "values": {"topic": "urn:coa:topic:jazz"}}],
        },
        "P",
    )
    return segment.segment_id


def test_a_count_metric_on_the_segment_is_a_typed_refusal_not_a_key_error() -> None:
    catalog = _catalog()
    segment_id = _filtered_metric(catalog, "COUNT")
    with pytest.raises(ModelError) as refused:
        compile_fragment(catalog, "N1", segment_id, class_names={TOPIC_IRI: "topic"})
    assert refused.value.code == UNSUPPORTED_CAPABILITY
    assert "COUNT" in str(refused.value)


def test_a_sum_metric_on_the_segment_still_compiles_as_its_measure() -> None:
    catalog = _catalog()
    segment_id = _filtered_metric(catalog, "SUM")
    _, spec = compile_fragment(catalog, "N1", segment_id, class_names={TOPIC_IRI: "topic"})
    assert [(m.name, m.agg) for m in spec.measures] == [("fans_sum", "sum")]


@pytest.mark.parametrize("agg", ["SUM", "COUNT"])
def test_a_metric_over_a_dataset_outside_the_fragment_is_not_one_of_its_measures(agg: str) -> None:
    catalog = _catalog()
    segment_id = _filtered_metric(catalog, "SUM")
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [{"name": n, "datatype": "string"} for n in ("order_id", "affinity_id")]
            + [{"name": "amount", "datatype": "decimal"}],
        },
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "orders_to_affinities",
            "from": "orders",
            "to": "affinities",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["affinity_id"],
            "toColumns": ["affinity_id"],
        },
    )
    catalog.create_metric(
        "N1",
        {
            "name": "fan_revenue",
            "dataset": "orders",
            "measure": {"agg": agg, "field": "orders.amount"},
            "filters": [{"segment": segment_id, "values": {"topic": "urn:coa:topic:jazz"}}],
        },
        "P",
    )
    _, spec = compile_fragment(catalog, "N1", segment_id, class_names={TOPIC_IRI: "topic"})
    assert [m.name for m in spec.measures] == ["fans_sum"]


@pytest.mark.parametrize(
    ("declaration", "base", "scope", "declared"),
    [
        ({}, "affinities", "members", "many_to_one"),
        ({"cardinality": "ONE_TO_ONE", "fromColumns": ["affinity_id"]}, "members", "affinities", "one_to_one"),
    ],
    ids=["many-to-one", "one-to-one"],
)
def test_a_demoted_relationship_joins_as_one_to_many(declaration: dict, base: str, scope: str, declared: str) -> None:
    # Demoted: the data contradicts the declared cardinality, so the join may fan out and a SUM or AVG over it
    # must be refused, not double-counted. Only "one_to_many" makes the composer apply that rule.
    catalog = _catalog({**AFFINITIES_TO_MEMBERS, **declaration})
    [rel] = catalog.relationships("N1")
    datasets = catalog.get_dataset("N1", base), catalog.get_dataset("N1", scope)
    assert _join(rel, *datasets)["relationship"] == declared
    assert _join(replace(rel, demoted=True), *datasets)["relationship"] == "one_to_many"
