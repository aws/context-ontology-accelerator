# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed metric's ``fragment`` and ``sparqlStatement`` measure forms.

A metric-store fragment metric can be held by a governed metric as ``measure.fragment``: its FragmentSpec storage
dict, unchanged. A raw SPARQL metric is ``measure.sparqlStatement``, read-only in this release: a stored one reads,
but no write path creates or updates one (reader-first). A fragment metric is written through the catalog like any
other.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import FragmentMeasure, SparqlStatementMeasure, decode_metric, encode_metric
from coa_common.governed_model.refusals import (
    INVALID_DATASET,
    SCHEMA_VALIDATION,
    UNDECLARED_FIELD,
    UNSUPPORTED_KIND,
    ModelError,
)
from coa_common.governed_model.sources import Source
from coa_common.governed_model.store import EnvelopeStore

pytestmark = pytest.mark.unit

PAID_WITH_SPEC: dict[str, Any] = {
    "member_key": "c.customer_unique_id",
    "joins": [
        {
            "table": "orders",
            "alias": "o",
            "on": [{"left": "o.customer_id", "right": "c.customer_id"}],
            "relationship": "one_to_many",
        }
    ],
    "filters": [{"column": "o.payment_type", "op": "eq", "param": "payment_type", "value": None}],
    "parameters": [
        {
            "name": "payment_type",
            "type": "entity",
            "minimum": None,
            "maximum": None,
            "entity_class": "payment_type",
            "allowed_values": [],
            "omit_when_negated": False,
        }
    ],
    "presets": {},
    "dimensions": {"state": "c.customer_state"},
    "dimension_joins": {},
    "subject": ["customers"],
    "numeric": [],
    "measures": [],
}
SCHEMA = "https://example.test/affinity/schema/"


# -- the governed fragment measure form --------------------------------------------------------------------------------

FRAGMENT_METRIC = {
    "name": "paid_with",
    "description": "Customers who paid with a payment type",
    "measure": {"fragment": {"spec": PAID_WITH_SPEC, "sourceTable": "customers", "dataSourceId": "ds-1"}},
}


def test_a_governed_metric_holds_a_fragment_spec_unchanged() -> None:
    metric = decode_metric(copy.deepcopy(FRAGMENT_METRIC), "01JFRAGMENT000000000000000")
    assert isinstance(metric.measure, FragmentMeasure)
    assert (metric.measure.source_table, metric.measure.data_source_id) == ("customers", "ds-1")
    assert encode_metric(metric) == FRAGMENT_METRIC


@pytest.mark.parametrize(
    ("fragment", "code"),
    [
        ({"spec": "member_key", "sourceTable": "customers", "dataSourceId": "ds-1"}, SCHEMA_VALIDATION),
        ({"spec": {"joins": []}, "sourceTable": "customers", "dataSourceId": "ds-1"}, SCHEMA_VALIDATION),
        ({"spec": {"member_key": "c.id", "joins": "o"}, "sourceTable": "customers", "dataSourceId": "ds-1"},
         SCHEMA_VALIDATION),
        ({"spec": PAID_WITH_SPEC, "sourceTable": "customers"}, SCHEMA_VALIDATION),
        ({"spec": PAID_WITH_SPEC, "sourceTable": "customers", "dataSourceId": "ds-1", "dialects": {}},
         UNDECLARED_FIELD),
    ],
    ids=["spec-not-an-object", "no-member-key", "malformed-spec", "no-source", "unknown-member"],
)  # fmt: skip
def test_a_fragment_measure_that_is_not_a_fragment_is_refused(fragment: dict[str, Any], code: str) -> None:
    with pytest.raises(ModelError) as refused:
        decode_metric({"name": "paid_with", "measure": {"fragment": fragment}}, "01JFRAGMENT000000000000000")
    assert refused.value.code == code


def test_a_measure_still_has_exactly_one_form() -> None:
    statement = {"dialects": {"TRINO": "SELECT 1"}, "sourceTable": "t", "dataSourceId": "ds-1"}
    both = {**FRAGMENT_METRIC["measure"], "sqlStatement": statement}
    with pytest.raises(ModelError, match="exactly one form"):
        decode_metric({"name": "paid_with", "measure": both}, "01JFRAGMENT000000000000000")


SPARQL_METRIC = {
    "name": "housemates_streaming",
    "description": "Housemates with any streaming affinity",
    "measure": {
        "sparqlStatement": {
            "query": f"SELECT (COUNT(DISTINCT ?h) AS ?n) WHERE {{ ?h <{SCHEMA}appAffinity> ?a }}",
            "dataSourceId": "affinity_graph",
        }
    },
}


def test_a_governed_metric_holds_a_raw_sparql_statement() -> None:
    metric = decode_metric(copy.deepcopy(SPARQL_METRIC), "01JSPARQL00000000000000000")
    assert isinstance(metric.measure, SparqlStatementMeasure)
    assert metric.measure.data_source_id == "affinity_graph"
    assert encode_metric(metric) == SPARQL_METRIC


@pytest.mark.parametrize(
    ("statement", "code"),
    [
        ({"query": "", "dataSourceId": "g"}, SCHEMA_VALIDATION),
        ({"query": 7, "dataSourceId": "g"}, SCHEMA_VALIDATION),
        ({"query": "SELECT ?s WHERE { ?s ?p ?o }"}, SCHEMA_VALIDATION),
        ({"query": "SELECT ?s WHERE { ?s ?p ?o }", "dataSourceId": "g", "dialects": {}}, UNDECLARED_FIELD),
    ],
    ids=["blank-query", "query-not-text", "no-source", "unknown-member"],
)
def test_a_sparql_statement_that_is_not_one_is_refused(statement: dict[str, Any], code: str) -> None:
    with pytest.raises(ModelError) as refused:
        decode_metric({"name": "n", "measure": {"sparqlStatement": statement}}, "01JSPARQL00000000000000000")
    assert refused.value.code == code


def _stored_catalog(document: dict[str, Any]) -> tuple[Catalog, EnvelopeStore]:
    store = EnvelopeStore()
    store.put(("N1", "metric", "01JSTORED00000000000000000"), copy.deepcopy(document), 1,
              {"definedBy": "R", "updatedBy": "R"})  # fmt: skip
    catalog = Catalog(store=store, require_segment_semantics=False)
    for source in ("ds-1", "affinity_graph"):
        catalog.register_source("N1", Source(source, "sql", "TRINO"))
    return catalog, store


def test_a_fragment_metric_is_created_and_updated_and_reads_back_as_written() -> None:
    catalog, _ = _stored_catalog(FRAGMENT_METRIC)
    labelled = {**FRAGMENT_METRIC, "name": "another", "label": "Another"}
    created = catalog.create_metric("N1", copy.deepcopy(labelled), "R")
    assert encode_metric(created) == labelled
    updated = catalog.update("N1", "metric", "01JSTORED00000000000000000", copy.deepcopy(FRAGMENT_METRIC), 1, "R")
    assert updated.revision == 2 and encode_metric(updated) == FRAGMENT_METRIC


def _on_table(document: dict[str, Any], table: str, name: str | None = None) -> dict[str, Any]:
    fragment = {**document["measure"]["fragment"], "sourceTable": table}
    return {**document, "name": name or document["name"], "measure": {"fragment": fragment}}


@pytest.mark.parametrize("table", ["my-db.orders", '"sales"."orders"', "a.b.c.d"])
def test_a_stored_fragment_on_any_table_text_still_reads_and_its_namespace_stays_writable(table: str) -> None:
    old = _on_table(FRAGMENT_METRIC, table)
    catalog, _ = _stored_catalog(old)
    assert catalog.get_metric("N1", "01JSTORED00000000000000000").measure.source_table == table
    created = catalog.create_metric("N1", copy.deepcopy({**FRAGMENT_METRIC, "name": "another"}), "R")
    renamed = catalog.update("N1", "metric", created.metric_id, {**FRAGMENT_METRIC, "name": "renamed"}, 1, "R")
    assert renamed.name == "renamed"


@pytest.mark.parametrize(
    "table", ["t; DROP TABLE orders", "t) UNION SELECT secret FROM vault", '"orders"', "оrders", "my-db.orders"]
)
def test_a_fragment_written_on_a_table_outside_the_table_name_rule_is_refused(table: str) -> None:
    catalog, store = _stored_catalog(FRAGMENT_METRIC)
    with pytest.raises(ModelError) as created:
        catalog.create_metric("N1", _on_table(FRAGMENT_METRIC, table, "another"), "R")
    with pytest.raises(ModelError) as updated:
        catalog.update("N1", "metric", "01JSTORED00000000000000000", _on_table(FRAGMENT_METRIC, table), 1, "R")
    assert (created.value.code, updated.value.code) == (SCHEMA_VALIDATION, SCHEMA_VALIDATION)
    assert "catalog.schema.table" in str(created.value)
    assert catalog.metric_ids("N1") == ["01JSTORED00000000000000000"]
    assert store.get(("N1", "metric", "01JSTORED00000000000000000")).revision == 1


def test_a_stored_sparql_metric_reads_but_is_never_written() -> None:
    """Reader-first: this release reads the form, and no write path makes one the previous release can't read."""
    document = SPARQL_METRIC
    catalog, store = _stored_catalog(document)
    assert encode_metric(catalog.get_metric("N1", "01JSTORED00000000000000000")) == document
    assert [m.name for m in catalog.metrics("N1")] == [document["name"]]
    with pytest.raises(ModelError) as created:
        catalog.create_metric("N1", copy.deepcopy({**document, "name": "another"}), "R")
    with pytest.raises(ModelError) as updated:
        catalog.update("N1", "metric", "01JSTORED00000000000000000", copy.deepcopy(document), 1, "R")
    assert (created.value.code, updated.value.code) == (UNSUPPORTED_KIND, UNSUPPORTED_KIND)
    assert "read-only" in str(created.value) and store.get(("N1", "metric", "01JSTORED00000000000000000")).revision == 1
    assert catalog.metric_ids("N1") == ["01JSTORED00000000000000000"]


def test_an_unregistered_source_still_fails_the_read_check() -> None:
    catalog = Catalog(store=_stored_catalog(FRAGMENT_METRIC)[1], require_segment_semantics=False)
    with pytest.raises(ModelError) as refused:
        catalog.get_metric("N1", "01JSTORED00000000000000000")
    assert refused.value.code == INVALID_DATASET


def test_a_read_only_form_is_refused_as_read_only_before_any_source_check() -> None:
    """No source is registered: the refusal still says the form is read-only, on create and on update."""
    document = SPARQL_METRIC
    catalog, store = _stored_catalog(document)
    bare = Catalog(store=store, require_segment_semantics=False)
    with pytest.raises(ModelError) as created:
        bare.create_metric("N1", copy.deepcopy({**document, "name": "another"}), "R")
    with pytest.raises(ModelError) as updated:
        bare.update("N1", "metric", "01JSTORED00000000000000000", copy.deepcopy(document), 1, "R")
    assert (created.value.code, updated.value.code) == (UNSUPPORTED_KIND, UNSUPPORTED_KIND)


def _from_a_later_release(document: dict[str, Any]) -> dict[str, Any]:
    """``document`` as a later release might write it: its read-only measure form carries a member this one lacks."""
    later = copy.deepcopy(document)
    (form,) = later["measure"]
    later["measure"][form]["version"] = 2
    return later


def test_a_read_only_form_from_a_later_release_is_refused_as_read_only_not_as_malformed() -> None:
    """The form's name is enough: a later release's record of it is unsupported_kind, before its members are read."""
    document = SPARQL_METRIC
    catalog, _ = _stored_catalog(document)
    later = _from_a_later_release(document)
    with pytest.raises(ModelError) as created:
        catalog.create_metric("N1", copy.deepcopy({**later, "name": "another"}), "R")
    with pytest.raises(ModelError) as updated:
        catalog.update("N1", "metric", "01JSTORED00000000000000000", copy.deepcopy(later), 1, "R")
    assert (created.value.code, updated.value.code) == (UNSUPPORTED_KIND, UNSUPPORTED_KIND)
