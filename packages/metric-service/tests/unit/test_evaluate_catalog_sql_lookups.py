# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The evaluate catalog lists the lookup dataset a SQL segment's entity parameter names its members in.

Tier 1 reads a SQL entity parameter's values and labels from that dataset, as it reads a graph class's members, so
the catalog must carry it and the relationship to it. A dataset no listed object reads stays out.
"""

from __future__ import annotations

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics.api.evaluate_catalog import catalog_view

pytestmark = pytest.mark.unit

NS = "N1"


def _catalog(*, entity_parameter: bool = True, entity_scoped: bool = False) -> Catalog:
    catalog = Catalog()
    catalog.register_source(NS, Source("S1", "sql", "TRINO"))
    field = lambda name, datatype="string": {"name": name, "datatype": datatype}  # noqa: E731
    housemates = {"dataSourceId": "S1", "table": "db.housemates"}
    catalog.create_dataset(
        NS, {"name": "housemates", "source": housemates, "primaryKey": ["housemate"], "fields": [field("housemate")]}
    )
    catalog.create_dataset(
        NS,
        {
            "name": "genre_affinities",
            "source": {"dataSourceId": "S1", "table": "db.genre_affinities"},
            "primaryKey": ["affinity"],
            "fields": [field("affinity"), field("housemate"), field("target"), field("affinity_score", "decimal")],
        },
    )
    catalog.create_dataset(
        NS, {"name": "genre_lookup", "source": {"dataSourceId": "S1", "table": "db.genres"}, "primaryKey": ["genre"],
             "fields": [field("genre"), field("genre_name")]},
    )  # fmt: skip
    catalog.create_dataset(
        NS, {"name": "unrelated", "source": {"dataSourceId": "S1", "table": "db.unrelated"}, "primaryKey": ["id"],
             "fields": [field("id")]},
    )  # fmt: skip
    for name, source, target, column, key in (
        ("affinities_to_housemates", "genre_affinities", "housemates", "housemate", "housemate"),
        ("affinities_to_genres", "genre_affinities", "genre_lookup", "target", "genre"),
    ):
        catalog.create_relationship(
            NS,
            {"name": name, "from": source, "to": target, "cardinality": "MANY_TO_ONE",
             "fromColumns": [column], "toColumns": [key]},
        )  # fmt: skip
    catalog.create_entity(
        NS, {"name": "housemate", "identity": {"kind": "SQL_KEY", "dataset": "housemates", "key": ["housemate"]}}
    )
    target = (
        {"name": "target", "type": "entity", "entityClass": "https://example.test/ontology#Genre", "operator": "="}
        if entity_parameter
        else {"name": "target", "type": "enum", "allowedValues": ["comedy"], "operator": "="}
    )
    scope = {"dataset": "genre_affinities"}
    if entity_scoped:
        entity = catalog.create_entity(
            NS,
            {"name": "affinity", "identity": {"kind": "SQL_KEY", "dataset": "genre_affinities", "key": ["affinity"]}},
        )
        scope = {"entityId": entity.entity_id}
    catalog.create_segment(
        NS,
        {
            "name": "interest_genre",
            "scope": scope,
            "parameters": [target, {"name": "minScore", "type": "number", "operator": ">"}],
            "absence": "no_row_or_edge",
            "body": {"sqlText": "target = :target AND affinity_score > :minScore"},
        },
    )
    return catalog


def test_a_sql_entity_parameter_lists_its_lookup_dataset_and_the_relationship_to_it() -> None:
    view = catalog_view(_catalog(), NS)
    assert {d["name"] for d in view["datasets"]} == {"housemates", "genre_affinities", "genre_lookup"}
    assert {r["name"] for r in view["relationships"]} == {"affinities_to_housemates", "affinities_to_genres"}


def test_an_enum_parameter_reads_no_lookup() -> None:
    view = catalog_view(_catalog(entity_parameter=False), NS)
    assert {d["name"] for d in view["datasets"]} == {"housemates", "genre_affinities"}
    assert {r["name"] for r in view["relationships"]} == {"affinities_to_housemates"}


def test_an_entity_scoped_segment_lists_its_lookup_too() -> None:
    view = catalog_view(_catalog(entity_scoped=True), NS)
    assert "genre_lookup" in {d["name"] for d in view["datasets"]}
    assert "affinities_to_genres" in {r["name"] for r in view["relationships"]}
