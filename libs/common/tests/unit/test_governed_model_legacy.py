# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Legacy records and old clients; language neutrality."""

from __future__ import annotations

import json
import re

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.calls import evaluate, plan_call
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import (
    WriteGate,
    backfill_metric_ids,
    export_namespace,
    import_legacy_metrics,
    import_namespace,
    list_metrics_page,
)
from coa_common.governed_model.metrics import canonical_metric_request
from coa_common.governed_model.sources import Source
from pydantic import BaseModel, ConfigDict

pytestmark = pytest.mark.unit

ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
MAIN_RECORDS = [
    {
        "metricId": "01J0000000000000000000LEG1",
        "name": "monthly_revenue",
        "description": "Total revenue",
        "expression": {
            "dialects": [
                {"dialect": "TRINO", "expression": "SELECT SUM(total) FROM orders"},
                {"dialect": "POSTGRESQL", "expression": "SELECT SUM(total)::numeric FROM orders"},
            ]
        },
        "dataSourceId": "S1",
        "sourceTable": "orders",
        "defaultTimeGrain": "MONTH",
        "returnType": "decimal",
    },
    {
        "name": "orders_count",
        "description": "Orders",
        "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT COUNT(*) FROM orders"}]},
        "dataSourceId": "S1",
        "sourceTable": "orders",
    },
]


class _LegacyDialect(BaseModel):
    dialect: str
    expression: str


class _LegacyExpression(BaseModel):
    dialects: list[_LegacyDialect]


class _LegacyMetric(BaseModel):
    """main's strict MetricDefinition: name, description, expression, dataSourceId, sourceTable required."""

    model_config = ConfigDict(extra="allow")
    name: str
    description: str
    expression: _LegacyExpression
    dataSourceId: str  # noqa: N815 - wire name
    sourceTable: str  # noqa: N815 - wire name


def _by_dialect(expression: dict) -> dict[str, str]:
    return {d["dialect"]: d["expression"] for d in expression["dialects"]}


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [{"name": "order_id", "datatype": "string"}, {"name": "total", "datatype": "decimal"}],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "members",
            "source": {"dataSourceId": "G1", "graphClass": "https://example.test/Member"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    return catalog


def _imported() -> tuple[Catalog, list[dict]]:
    catalog = _catalog()
    records = backfill_metric_ids(MAIN_RECORDS, new_id=lambda: "01J0000000000000000000NEW1")
    import_legacy_metrics(catalog, "N1", records, principal="migration")
    return catalog, records


def test_metric_id_backfill_before_write_gate() -> None:
    gate = WriteGate()
    assert not gate.open_for(MAIN_RECORDS)
    records = backfill_metric_ids(MAIN_RECORDS, new_id=lambda: "01J0000000000000000000NEW1")
    assert [r["metricId"] for r in records] == ["01J0000000000000000000LEG1", "01J0000000000000000000NEW1"]
    assert "metricId" not in MAIN_RECORDS[1]
    assert gate.open_for(records)
    catalog = _catalog()
    with pytest.raises(refusals.ModelError) as caught:
        import_legacy_metrics(catalog, "N1", MAIN_RECORDS, principal="migration")
    assert caught.value.code == refusals.BACKFILL_PENDING
    assert catalog.metric_ids("N1") == []


def test_legacy_record_served_identically() -> None:
    catalog, records = _imported()
    page = list_metrics_page(catalog, "N1")
    by_name = {item["name"]: item for item in page}
    for record in records:
        item = by_name[record["name"]]
        for key in ("metricId", "description", "dataSourceId", "sourceTable"):
            assert item[key] == record[key]
        assert _by_dialect(item["expression"]) == _by_dialect(record["expression"])
        _LegacyMetric.model_validate(item)
    stored = catalog.get_metric("N1", records[0]["metricId"])
    assert stored.measure.__class__.__name__ == "SqlStatementMeasure"
    assert (stored.default_time_grain, stored.return_type) == ("MONTH", "decimal")


def test_legacy_dialect_variants_served_unreconciled() -> None:
    catalog, records = _imported()
    item = {i["name"]: i for i in list_metrics_page(catalog, "N1")}["monthly_revenue"]
    assert _by_dialect(item["expression"]) == _by_dialect(MAIN_RECORDS[0]["expression"])
    assert len({d["expression"] for d in item["expression"]["dialects"]}) == 2


def test_mixed_page_is_read_by_a_legacy_consumer() -> None:
    catalog, _ = _imported()
    catalog.create_metric(
        "N1", {"name": "total_v2", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.total"}}, "P"
    )
    member = catalog.create_entity(
        "N1",
        {
            "name": "member",
            "identity": {"kind": "RDF_IRI", "class": "https://example.test/Member", "memberVariable": "member"},
        },
    )
    assert member.entity_id
    default_page = list_metrics_page(catalog, "N1")
    for item in default_page:
        _LegacyMetric.model_validate(item)
    assert {i["name"] for i in default_page} == {"monthly_revenue", "orders_count"}
    opted = list_metrics_page(catalog, "N1", include_expressionless=True)
    assert {i["name"] for i in opted} == {"monthly_revenue", "orders_count", "total_v2"}
    target = {i["name"]: i for i in opted}["total_v2"]
    assert "expression" not in target
    assert target["measure"] == {"agg": "SUM", "field": "orders.total"}


def test_call_and_export_on_corrupt_record() -> None:
    catalog, records = _imported()
    good = catalog.create_metric(
        "N1", {"name": "total_v2", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.total"}}, "P"
    )
    raw = json.loads(catalog.raw("N1", "metric", good.metric_id))
    raw["document"]["measure"] = {"agg": "SUM"}
    catalog.load_raw("N1", "metric", good.metric_id, json.dumps(raw))
    executions: list[object] = []
    with pytest.raises(refusals.ModelError) as caught:
        evaluate(catalog, "N1", {"read": "MEASURE", "metrics": [good.metric_id]}, executions.append)
    assert caught.value.code == refusals.SCHEMA_VALIDATION
    assert executions == []
    exported = export_namespace(catalog, "N1")
    assert good.metric_id not in {d["key"] for d in exported["documents"]}
    assert {"kind": "metric", "key": good.metric_id, "code": refusals.CORRUPT_RECORD} in exported["loss"]
    assert {d["key"] for d in exported["documents"]} >= {records[0]["metricId"], "orders", "members"}
    assert all("document" in d and d["document"] for d in exported["documents"])


def test_request_response_language_neutral() -> None:
    catalog = _catalog()
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [{"name": "customer_id", "datatype": "string"}],
        },
    )
    sql_entity = catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )
    graph_entity = catalog.create_entity(
        "N1",
        {
            "name": "member",
            "identity": {"kind": "RDF_IRI", "class": "https://example.test/Member", "memberVariable": "member"},
        },
    )
    plans = [plan_call(catalog, "N1", {"read": "COUNT", "entity": e.entity_id}) for e in (sql_entity, graph_entity)]
    assert [sorted(vars(p)) for p in plans] == [sorted(vars(plans[0]))] * 2
    assert [p.required for p in plans] == [("read:COUNT",), ("read:COUNT",)]


def test_new_refusal_codes_are_language_neutral() -> None:
    sealed = {
        "schema_validation",
        "undeclared_field",
        "unsupported_syntax",
        "invalid_dataset",
        "out_of_bounds",
        "unbound_parameter",
    }
    codes = {v for k, v in vars(refusals).items() if k.isupper() and isinstance(v, str)}
    new = codes - sealed
    assert new
    for code in new:
        assert not re.search(r"sql|sparql|rdf|iri|graph|predicate", code), code


def _ordered(name: str, *pairs: tuple[str, str]) -> dict:
    return {
        "metricId": f"01J00000000000000000000{name[:3].upper()}",
        "name": name,
        "description": name,
        "expression": {"dialects": [{"dialect": d, "expression": e} for d, e in pairs]},
        "dataSourceId": "S1",
        "sourceTable": "orders",
    }


def test_legacy_dialect_order_is_kept_through_store_and_listing() -> None:
    catalog = _catalog()
    records = [
        _ordered("pg_first", ("POSTGRESQL", "SELECT 1 AS pg"), ("MYSQL", "SELECT 1 AS my")),
        _ordered("trino_first", ("TRINO", "SELECT 1 AS t"), ("POSTGRESQL", "SELECT 1 AS p")),
    ]
    import_legacy_metrics(catalog, "N1", records, principal="migration")
    by_name = {item["name"]: item for item in list_metrics_page(catalog, "N1")}
    for record in records:
        assert by_name[record["name"]]["expression"] == record["expression"]
        stored = catalog.get_metric("N1", record["metricId"])
        assert [d for d, _ in stored.measure.dialects] == [d["dialect"] for d in record["expression"]["dialects"]]


def test_a_duplicate_dialect_is_refused_not_collapsed() -> None:
    twice = _ordered("twice", ("TRINO", "SELECT 1 AS first"), ("TRINO", "SELECT 1 AS second"))
    with pytest.raises(refusals.ModelError) as caught:
        canonical_metric_request({k: v for k, v in twice.items() if k != "metricId"})
    assert caught.value.code == refusals.SCHEMA_VALIDATION
    assert "TRINO" in caught.value.message


def test_a_sorted_dialect_list_stores_exactly_as_before() -> None:
    catalog = _catalog()
    record = _ordered("sorted_pair", ("POSTGRESQL", "SELECT 1 AS p"), ("TRINO", "SELECT 1 AS t"))
    import_legacy_metrics(catalog, "N1", [record], principal="migration")
    document = json.loads(catalog.raw("N1", "metric", record["metricId"]))["document"]
    assert document["measure"] == {
        "sqlStatement": {
            "dialects": {"POSTGRESQL": "SELECT 1 AS p", "TRINO": "SELECT 1 AS t"},
            "sourceTable": "orders",
            "dataSourceId": "S1",
        }
    }


@pytest.mark.parametrize("replace", [False, True], ids=["create", "replace"])
def test_an_import_naming_one_record_twice_is_refused_before_any_write(replace: bool) -> None:
    """One write names each record once: a second copy can't silently win over the first (or merge with it)."""
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    dataset = {"name": "orders", "source": {"dataSourceId": "S1", "table": "orders"}, "primaryKey": ["id"],
               "fields": [{"name": "id", "datatype": "string"}]}  # fmt: skip
    if replace:  # with something on it, so a replace updates the dataset in place instead of recreating it
        catalog.create_dataset("N1", dataset)
        catalog.create_entity(
            "N1", {"name": "order", "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["id"]}}, entity_id="E1"
        )
    wider = [{**dataset, "fields": [*dataset["fields"], {"name": extra, "datatype": "string"}]}
             for extra in ("market", "region")]  # fmt: skip
    exported = {"documents": [{"kind": "dataset", "key": "orders", "document": d} for d in wider], "loss": []}
    before = export_namespace(catalog, "N1")
    with pytest.raises(refusals.ModelError) as refused:
        import_namespace(catalog, "N1", exported, "R", replace=replace)
    assert refused.value.code == refusals.DUPLICATE_NAME and "orders" in str(refused.value)
    assert export_namespace(catalog, "N1") == before


@pytest.mark.parametrize("key", [None, ""], ids=["null", "empty"])
def test_two_new_objects_without_a_key_import_as_two(key: object) -> None:
    """A document without a key is a new object (its key minted): two of one kind are two objects, not a repeat."""
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    dataset = {"name": "orders", "source": {"dataSourceId": "S1", "table": "orders"}, "primaryKey": ["id"],
               "fields": [{"name": "id", "datatype": "string"}, {"name": "total", "datatype": "decimal"}]}  # fmt: skip
    metrics = [
        {"name": name, "dataset": "orders", "measure": {"agg": agg, "field": field}}
        for name, agg, field in (("rev", "SUM", "orders.total"), ("top", "MAX", "orders.total"))
    ]
    documents = [{"kind": "dataset", "key": "orders", "document": dataset}]
    documents += [{"kind": "metric", "key": key, "document": m} for m in metrics]
    report = import_namespace(catalog, "N1", {"documents": documents, "loss": []}, "R")
    assert report["imported"] == 3, report
    assert sorted(m.name for m in catalog.metrics("N1")) == ["rev", "top"]
