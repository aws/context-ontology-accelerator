# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discovery binds SQL scopes to members independently of unrelated entity ordering."""

from __future__ import annotations

from typing import Any

import pytest
from coa_authorization.schema_visibility import SchemaVisibility
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_common.governed_model.store import EnvelopeStore
from coa_metrics import readable_catalog
from coa_metrics.api.evaluate_catalog import catalog_view
from coa_metrics.api.schema_visibility import withhold_catalog_schema
from coa_metrics.metric_grant import MetricGrant

pytestmark = pytest.mark.unit
NS = "N1"


def _catalog(store: EnvelopeStore | None = None) -> Catalog:
    catalog = Catalog(store=store, require_segment_semantics=False)
    catalog.register_source(NS, Source("S1", "sql", "POSTGRESQL"))
    for name, key, fields in (
        ("unrelated", "other_id", [("other_id", "string")]),
        ("households", "household_id", [("household_id", "string"), ("region", "string")]),
        ("app_scores", "household_id", [("household_id", "string"), ("score", "decimal")]),
    ):
        catalog.create_dataset(
            NS,
            {
                "name": name,
                "source": {"dataSourceId": "S1", "table": name},
                "primaryKey": [key],
                "fields": [{"name": field, "datatype": datatype} for field, datatype in fields],
            },
        )
    catalog.create_entity(
        NS,
        {"name": "unrelated", "identity": {"kind": "SQL_KEY", "dataset": "unrelated", "key": ["other_id"]}},
        entity_id="E_OTHER",
    )
    catalog.create_entity(
        NS,
        {"name": "household", "identity": {"kind": "SQL_KEY", "dataset": "households", "key": ["household_id"]}},
        entity_id="E_HOUSEHOLD",
    )
    catalog.create_relationship(
        NS,
        {
            "name": "scores_to_households",
            "from": "app_scores",
            "to": "households",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["household_id"],
            "toColumns": ["household_id"],
        },
    )
    catalog.create_segment(
        NS,
        {"name": "appAffinity", "scope": {"dataset": "app_scores"}, "body": {"sqlText": "score > 0.8"}},
        segment_id="APP",
    )
    catalog.create_metric(
        NS, {"name": "affinity", "dataset": "app_scores", "measure": {"agg": "SUM", "field": "app_scores.score"}}, "P"
    )
    return catalog


@pytest.fixture(autouse=True)
def _no_metric_store_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coa_metrics.api.evaluate_catalog.catalog_shadow_warnings", lambda *args: [])


def _named(view: dict[str, Any], kind: str, name: str) -> dict[str, Any]:
    return next(row for row in view[kind] if row["name"] == name)


def test_dataset_scope_names_its_related_member_entity_without_rewriting_scope() -> None:
    catalog = _catalog()
    view = catalog_view(catalog, NS)
    segment = _named(view, "segments", "appAffinity")
    assert segment["entity"] == "household"
    assert segment["scope"] == {"dataset": "app_scores"}
    assert catalog.get_segment(NS, "APP").scope.entity_id is None
    assert _named(view, "metrics", "affinity")["entities"] == ["household"]


def test_explicit_scope_names_the_entity_instead_of_its_minted_id() -> None:
    catalog = _catalog()
    catalog.create_segment(
        NS,
        {"name": "allHouseholds", "scope": {"entityId": "E_HOUSEHOLD"}, "body": {"sqlText": "household_id <> ''"}},
        segment_id="ALL",
    )
    segment = _named(catalog_view(catalog, NS), "segments", "allHouseholds")
    assert segment["entity"] == "household"
    assert segment["scope"] == {"entityId": "E_HOUSEHOLD"}


def test_member_binding_survives_source_schema_withholding() -> None:
    view = withhold_catalog_schema(catalog_view(_catalog(), NS), SchemaVisibility(source=False, ontology=False))
    segment = _named(view, "segments", "appAffinity")
    assert segment["entity"] == "household"
    assert segment["scope"] == {}
    assert "body" not in segment
    metric = _named(view, "metrics", "affinity")
    assert metric["entities"] == ["household"]
    assert "dataset" not in metric


def test_binding_never_exposes_an_entity_hidden_by_the_table_grant() -> None:
    grant = MetricGrant(
        surface="GetEvaluateCatalog",
        namespace=NS,
        allowed=None,
        strict=True,
        data_profile={"tableAllowlist": ["app_scores"]},
    )
    view = catalog_view(_catalog(), NS, grant)
    assert view["entities"] == []
    assert "entity" not in _named(view, "segments", "appAffinity")
    assert _named(view, "metrics", "affinity")["entities"] == []


def test_missing_segment_entity_is_not_replaced_with_an_unrelated_entity() -> None:
    catalog = _catalog()
    catalog.create_dataset(
        NS,
        {
            "name": "orphan",
            "source": {"dataSourceId": "S1", "table": "orphan"},
            "primaryKey": ["id"],
            "fields": [{"name": "id", "datatype": "string"}],
        },
    )
    catalog.create_segment(
        NS,
        {"name": "orphanMembers", "scope": {"dataset": "orphan"}, "body": {"sqlText": "id <> ''"}},
        segment_id="ORPHAN",
    )
    assert "entity" not in _named(catalog_view(catalog, NS), "segments", "orphanMembers")


def test_multiple_member_bindings_are_reported_without_choosing_one() -> None:
    catalog = _catalog()
    catalog.create_dataset(
        NS,
        {
            "name": "users",
            "source": {"dataSourceId": "S1", "table": "users"},
            "primaryKey": ["id"],
            "fields": [{"name": "id", "datatype": "string"}],
        },
    )
    catalog.create_entity(NS, {"name": "user", "identity": {"kind": "SQL_KEY", "dataset": "users", "key": ["id"]}})
    catalog.create_relationship(
        NS,
        {
            "name": "scores_to_users",
            "from": "app_scores",
            "to": "users",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["household_id"],
            "toColumns": ["id"],
        },
    )
    view = catalog_view(catalog, NS)
    assert "entity" not in _named(view, "segments", "appAffinity")
    assert sorted(_named(view, "metrics", "affinity")["entities"]) == ["household", "user"]


def test_ambiguous_metric_join_is_not_advertised_as_compatible() -> None:
    catalog = _catalog()
    catalog.create_relationship(
        NS,
        {
            "name": "another_scores_join",
            "from": "app_scores",
            "to": "households",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["household_id"],
            "toColumns": ["household_id"],
        },
    )
    assert _named(catalog_view(catalog, NS), "metrics", "affinity")["entities"] == []


def test_binding_uses_stored_declarations_without_a_source_registry_lookup() -> None:
    store = EnvelopeStore()
    _catalog(store)
    view = catalog_view(Catalog(store=store, require_segment_semantics=False), NS)
    assert _named(view, "segments", "appAffinity")["entity"] == "household"
    assert _named(view, "metrics", "affinity")["entities"] == ["household"]


def test_hidden_metrics_contribute_no_binding_or_ambiguity_information() -> None:
    catalog = _catalog()
    catalog.create_metric(
        NS,
        {
            "name": "privateCount",
            "dataset": "unrelated",
            "measure": {"agg": "COUNT_DISTINCT", "field": "unrelated.other_id"},
        },
        "P",
    )
    grant = MetricGrant(surface="GetEvaluateCatalog", namespace=NS, allowed=frozenset(["affinity"]), strict=True)
    visible = readable_catalog.readable(catalog.store, NS, grant, require_segment_semantics=False)
    view = catalog_view(visible, NS, grant)
    assert [m["name"] for m in view["metrics"]] == ["affinity"]
    assert _named(view, "metrics", "affinity")["entities"] == ["household"]
    assert "privateCount" not in str(view)
