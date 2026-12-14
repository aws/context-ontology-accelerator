# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one metric model (``metric_model``) and the governed ``fragment`` measure form.

A metric reads as one shape with an explicit kind: ``aggregate`` (a fragment: entity, conditions, measures and an
engine part) or ``raw`` (statements run as written). The kind of an old record is computed on read. A SQL fragment
and a SPARQL segment have the same core members; only ``body`` names the engine. A metric-store fragment metric can
be held by a governed metric as ``measure.fragment``: its FragmentSpec storage dict, unchanged. A raw SPARQL metric
is ``measure.sparqlStatement``, read-only in this release: a stored one reads, but no write path creates or updates
one (reader-first). A fragment metric is written through the catalog like any other.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model import metric_model as mm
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
PAID_WITH = {
    "name": "paid_with",
    "description": "Customers who paid with a payment type",
    "label": None,
    "expression_dialects": [],
    "data_source_id": "ds-1",
    "source_table": "customers",
    "default_time_grain": None,
    "unit": None,
    "return_type": None,
    "ai_context": None,
    "ontology_concepts": [],
    "defined_by": "golden-importer",
    "effective_from": "2026-10-27",
    "query_backend": "SQL",
    "fragment": PAID_WITH_SPEC,
}
ORDER_COUNT = {
    **PAID_WITH,
    "name": "order_count",
    "description": "Orders placed",
    "expression_dialects": [{"dialect": "POSTGRESQL", "expression": "SELECT COUNT(order_id) FROM orders"}],
    "source_table": "orders",
    "fragment": None,
}
SCHEMA = "https://example.test/affinity/schema/"
HOUSEMATE = {
    "name": "housemate",
    "identity": {"kind": "RDF_IRI", "class": f"{SCHEMA}Housemate", "memberVariable": "member"},
    "dimensions": ["housemates.dma"],
    "matching": {"subject": [], "numeric": []},
}
APP_AFFINITY = {
    "name": "appAffinity",
    "scope": {"entityId": "housemate"},
    "parameters": [
        {"name": "app", "type": "entity", "entityClass": f"{SCHEMA}App"},
        {"name": "minScore", "type": "number", "minimum": "0", "maximum": "1", "default": "0.5", "operator": ">"},
    ],
    "presets": {},
    "body": {
        "sparql": {
            "languageVersion": "1.1",
            "memberVariable": "member",
            "pattern": [
                {"s": {"var": "member"}, "p": f"{SCHEMA}appAffinity", "o": {"var": "a"}},
                {"s": {"var": "a"}, "p": f"{SCHEMA}target", "o": {"param": "app"}},
                {"s": {"var": "a"}, "p": f"{SCHEMA}score", "o": {"var": "score"}},
            ],
            "filters": [{"var": "score", "op": "GT", "value": {"param": "minScore"}}],
        }
    },
    "absence": "no_row_or_edge",
}


def test_an_old_fragment_metric_reads_as_a_fragment_in_the_designs_shape() -> None:
    assert mm.from_metric_store(PAID_WITH) == {
        "name": "paid_with",
        "kind": "fragment",
        "description": "Customers who paid with a payment type",
        "definedBy": "golden-importer",
        "effectiveFrom": "2026-10-27",
        "fragment": {
            "entity": {
                "name": "customers",
                "dimensions": ["state"],
                "matching": {"subject": ["customers"], "numeric": []},
            },
            "conditions": {
                "parameters": [{"name": "payment_type", "type": "entity", "entityClass": "payment_type"}],
                "presets": {},
                "where": [{"term": "o.payment_type", "op": "EQ", "param": "payment_type"}],
            },
            "measures": [],
            "body": {
                "sql": {
                    "dataSourceId": "ds-1",
                    "table": "customers",
                    "key": "c.customer_unique_id",
                    "joins": PAID_WITH_SPEC["joins"],
                    "columns": {"state": "c.customer_state"},
                    "dimensionJoins": {},
                }
            },
        },
    }


def test_an_old_sql_metric_reads_as_raw_sql() -> None:
    view = mm.from_metric_store(ORDER_COUNT)
    assert view["kind"] == "raw"
    assert view["raw"] == {
        "sql": {"dataSourceId": "ds-1", "table": "orders", "dialects": ORDER_COUNT["expression_dialects"]}
    }
    assert "fragment" not in view


def test_the_kind_of_an_old_record_is_computed_on_read() -> None:
    assert (mm.record_kind(PAID_WITH), mm.record_kind(ORDER_COUNT)) == ("fragment", "raw")


def test_a_sparql_segment_reads_as_an_aggregate_in_the_same_shape() -> None:
    view = mm.from_segment(APP_AFFINITY, HOUSEMATE)
    assert view["kind"] == "fragment"
    fragment = view["fragment"]
    assert fragment["entity"] == {
        "id": "housemate",
        "name": "housemate",
        "dimensions": ["dma"],
        "matching": {"subject": [], "numeric": []},
    }
    assert fragment["conditions"]["where"] == [{"term": "?score", "op": "GT", "param": "minScore"}]
    assert fragment["measures"] == []
    assert fragment["body"]["sparql"]["class"] == f"{SCHEMA}Housemate"
    assert fragment["body"]["sparql"]["memberVariable"] == "member"
    assert fragment["body"]["sparql"]["columns"] == {"dma": "housemates.dma"}


def test_both_engines_share_the_core_members_and_differ_only_in_the_body() -> None:
    sql, sparql = mm.from_metric_store(PAID_WITH)["fragment"], mm.from_segment(APP_AFFINITY, HOUSEMATE)["fragment"]
    assert set(sql) - {"absence"} == set(sparql) - {"absence"} == {"entity", "conditions", "measures", "body"}
    assert set(sql["conditions"]) == set(sparql["conditions"]) == {"parameters", "presets", "where"}
    assert {k for w in sql["conditions"]["where"] for k in w} <= {"term", "op", "param", "value"}
    assert {k for w in sparql["conditions"]["where"] for k in w} <= {"term", "op", "param", "value"}
    assert (list(sql["body"]), list(sparql["body"])) == (["sql"], ["sparql"])


def test_each_view_has_an_exact_inverse() -> None:
    assert mm.to_metric_store(mm.from_metric_store(PAID_WITH)) == {
        **PAID_WITH,
        "fragment": FragmentSpec.from_dict(PAID_WITH_SPEC).to_dict(),
    }
    assert mm.to_metric_store(mm.from_metric_store(ORDER_COUNT)) == ORDER_COUNT
    assert mm.to_segment(mm.from_segment(APP_AFFINITY, HOUSEMATE)) == (APP_AFFINITY, HOUSEMATE)


EVERY_FIELD_SPEC: dict[str, Any] = {
    "member_key": "s.subscriber_id",
    "joins": [
        {"table": "events", "alias": "e", "on": [{"left": "e.subscriber_id", "right": "s.subscriber_id"}],
         "relationship": "one_to_many"},
    ],
    "filters": [
        {"column": "e.minutes", "op": "gte", "param": "min_minutes", "value": None},
        {"column": "e.kind", "op": "ne", "param": None, "value": "trial"},
    ],
    "parameters": [
        {"name": "min_minutes", "type": "number", "default": "30", "minimum": 0, "maximum": 600, "entity_class": "",
         "allowed_values": [], "omit_when_negated": True},
        {"name": "window", "type": "time_window", "minimum": None, "maximum": None, "entity_class": "",
         "allowed_values": [], "omit_when_negated": False},
        {"name": "tier", "type": "enum", "default": "gold", "minimum": None, "maximum": None, "entity_class": "",
         "allowed_values": ["gold", "silver"], "omit_when_negated": False},
        {"name": "genre", "type": "entity", "minimum": None, "maximum": None, "entity_class": "genre",
         "allowed_values": [], "omit_when_negated": False},
    ],
    "presets": {"heavy viewers": {"min_minutes": "120"}},
    "dimensions": {"region": "s.region", "plan": "p.name"},
    "dimension_joins": {
        "plan": {"table": "plans", "alias": "p", "on": [{"left": "p.plan_id", "right": "s.plan_id"}],
                 "relationship": "many_to_one"},
    },
    "subject": ["subscribers", "viewers"],
    "numeric": ["region"],
    "measures": [
        {"name": "minutes", "agg": "sum", "column": "w.minutes",
         "joins": [{"table": "watch", "alias": "w", "on": [{"left": "w.subscriber_id", "right": "s.subscriber_id"}],
                    "relationship": "one_to_many"}],
         "parameters": [{"name": "since", "type": "time_window", "minimum": None, "maximum": None, "entity_class": "",
                         "allowed_values": [], "omit_when_negated": False}],
         "filters": [{"column": "w.day", "op": "gte", "param": "since", "value": None}]},
        {"name": "members", "agg": "count", "column": "", "joins": [], "parameters": [], "filters": []},
    ],
}  # fmt: skip


def test_every_fragment_spec_field_has_a_place_in_the_model() -> None:
    """Measures with their own joins, filters and parameters, time_window and enum parameters, omit_when_negated,
    a fixed-value filter, join-backed dimensions, subject nouns and numeric dimensions all survive the round trip."""
    canonical = FragmentSpec.from_dict(copy.deepcopy(EVERY_FIELD_SPEC)).to_dict()
    view = mm.fragment_view(canonical, "ds-1", "subscribers")
    assert mm.fragment_record(view) == (canonical, "ds-1", "subscribers")
    (minutes, members) = view["measures"]
    assert minutes == {
        "name": "minutes",
        "agg": "SUM",
        "column": "w.minutes",
        "parameters": [{"name": "since", "type": "time_window"}],
        "where": [{"term": "w.day", "op": "GTE", "param": "since"}],
        "sql": {"joins": canonical["measures"][0]["joins"]},
    }
    assert members == {"name": "members", "agg": "COUNT"}
    assert view["conditions"]["parameters"][0]["omitWhenNegated"] is True
    assert view["conditions"]["where"][1] == {"term": "e.kind", "op": "NE", "value": "trial"}
    assert view["body"]["sql"]["dimensionJoins"] == {"plan": canonical["dimension_joins"]["plan"]}


def test_a_record_with_both_a_fragment_and_statements_is_not_shown_by_losing_one() -> None:
    with pytest.raises(mm.ModelViewError):
        mm.from_metric_store({**PAID_WITH, "expression_dialects": ORDER_COUNT["expression_dialects"]})


def test_a_governed_aggregate_metric_has_no_model_view_in_this_release() -> None:
    """A measure over a dataset's field, with its segments, is not one carrier: the view refuses it rather than
    showing it without them."""
    with pytest.raises(mm.ModelViewError, match="reads with its dataset and segments"):
        mm.from_governed_metric(
            {
                "name": "avg_income",
                "dataset": "housemate_members",
                "measure": {"agg": "AVG", "field": "housemate_members.income", "scale": 2},
                "filter": {"segment": "avg_income_segment"},
            }
        )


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
SQL_METRIC = {
    "name": "order_count",
    "description": "Orders placed",
    "measure": {
        "sqlStatement": {
            "dialects": {"TRINO": "SELECT COUNT(*) FROM orders", "POSTGRESQL": "SELECT COUNT(*) FROM orders"},
            "dialectOrder": ["TRINO", "POSTGRESQL"],
            "sourceTable": "orders",
            "dataSourceId": "ds-1",
        }
    },
    "effectiveFrom": "2026-10-27",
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


@pytest.mark.parametrize(
    ("document", "kind", "body"),
    [(SQL_METRIC, "raw", "raw"), (SPARQL_METRIC, "raw", "raw"), (FRAGMENT_METRIC, "fragment", "fragment")],
    ids=["sql-statement", "sparql-statement", "fragment"],
)
def test_a_governed_metric_reads_as_the_model_and_back(document: dict[str, Any], kind: str, body: str) -> None:
    canonical = encode_metric(decode_metric(copy.deepcopy(document), "01JVIEW0000000000000000000"))
    view = mm.from_governed_metric(canonical)
    assert (view["kind"], body in view) == (kind, True)
    assert mm.to_governed_metric(view) == canonical


def test_raw_bodies_name_their_engine() -> None:
    sql, sparql = mm.from_governed_metric(SQL_METRIC)["raw"], mm.from_governed_metric(SPARQL_METRIC)["raw"]
    assert sql == {
        "sql": {
            "dataSourceId": "ds-1",
            "table": "orders",
            "dialects": [
                {"dialect": "TRINO", "expression": "SELECT COUNT(*) FROM orders"},
                {"dialect": "POSTGRESQL", "expression": "SELECT COUNT(*) FROM orders"},
            ],
        }
    }
    assert sparql == {
        "sparql": {"dataSourceId": "affinity_graph", "query": SPARQL_METRIC["measure"]["sparqlStatement"]["query"]}
    }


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


SQL_KEY_ENTITY = {
    "name": "customer",
    "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]},
    "dimensions": ["customers.tier"],
    "matching": {"subject": [], "numeric": []},
}
ENTITY_SCOPED_SQL_SEGMENT = {
    "name": "gold_customers",
    "scope": {"entityId": "01JENTITYCUSTOMER000000000"},
    "parameters": [],
    "presets": {},
    "body": {"sql": {"predicate": {"all": [{"field": "tier", "op": "EQ", "value": {"string": "gold"}}]}}},
    "absence": "no_row_or_edge",
}


@pytest.mark.parametrize("entity", [SQL_KEY_ENTITY, None], ids=["with-its-entity", "entity-unknown"])
def test_an_sql_segment_scoped_to_an_sql_key_entity_reads_and_back(entity: dict[str, Any] | None) -> None:
    view = mm.from_segment(ENTITY_SCOPED_SQL_SEGMENT, entity, "01JENTITYCUSTOMER000000000")
    assert view["fragment"]["entity"]["id"] == "01JENTITYCUSTOMER000000000"
    assert mm.to_segment(view) == (ENTITY_SCOPED_SQL_SEGMENT, entity)


def test_entity_dimensions_with_the_same_field_name_are_both_kept() -> None:
    entity = {**HOUSEMATE, "dimensions": ["housemates.dma", "regions.dma"]}
    view = mm.from_segment(APP_AFFINITY, entity)
    assert len(view["fragment"]["entity"]["dimensions"]) == 2
    assert mm.to_segment(view) == (APP_AFFINITY, entity)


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


def test_a_parameter_default_of_zero_is_kept() -> None:
    """A default that is falsy (0) is a default all the same: the view shows it and the record gets it back."""
    spec = copy.deepcopy(PAID_WITH_SPEC)
    spec["parameters"] = [{**spec["parameters"][0], "name": "payment_type", "type": "number", "default": 0}]
    view = mm.from_metric_store({**PAID_WITH, "fragment": spec})
    assert view["fragment"]["conditions"]["parameters"][0]["default"] == 0
    assert mm.to_metric_store(view)["fragment"]["parameters"][0]["default"] == 0


def test_a_sparql_comparison_whose_term_is_not_a_variable_is_not_written() -> None:
    view = mm.from_segment(APP_AFFINITY, HOUSEMATE)
    view["fragment"]["conditions"]["where"] = [{"term": "score", "op": "GT", "param": "minScore"}]
    with pytest.raises(mm.ModelViewError):
        mm.to_segment(view)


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


@pytest.mark.parametrize("default", [0, "", False], ids=["zero", "empty", "false"])
def test_a_falsy_parameter_default_is_kept_by_the_view(default: object) -> None:
    spec = copy.deepcopy(EVERY_FIELD_SPEC)
    spec["parameters"][0]["default"] = default
    back = mm.to_metric_store(mm.from_metric_store({**PAID_WITH, "fragment": spec}))
    assert back["fragment"]["parameters"][0]["default"] == default


def test_a_sparql_comparison_whose_term_is_not_a_variable_is_refused() -> None:
    view = mm.from_segment(APP_AFFINITY, HOUSEMATE)
    view["fragment"]["conditions"]["where"][0]["term"] = "score"
    with pytest.raises(mm.ModelViewError, match="is a \\?variable"):
        mm.to_segment(view)
