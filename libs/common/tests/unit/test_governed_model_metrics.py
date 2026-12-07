# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metrics as stored objects, their measures included."""

from __future__ import annotations

import re
import sqlite3
from decimal import Decimal

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import MEASURE_CODECS, decode_measure, encode_metric, render_measure_sql
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
ORDERS = {
    "name": "orders",
    "source": {"dataSourceId": "S1", "table": "orders"},
    "primaryKey": ["order_id"],
    "fields": [
        {"name": "order_id", "datatype": "string"},
        {"name": "customer_id", "datatype": "string"},
        {"name": "amount", "datatype": "decimal"},
        {"name": "status", "datatype": "string", "dimension": True},
        {"name": "order_date", "datatype": "date", "dimension": {"isTime": True, "grains": ["DAY", "MONTH"]}},
    ],
}
CUSTOMERS = {
    "name": "customers",
    "source": {"dataSourceId": "S1", "table": "customers"},
    "primaryKey": ["customer_id"],
    "fields": [
        {"name": "customer_id", "datatype": "string"},
        {"name": "email", "datatype": "string"},
        {"name": "region", "datatype": "string", "dimension": True},
        {"name": "is_test", "datatype": "boolean"},
    ],
}
STAFF = {
    "name": "staff",
    "source": {"dataSourceId": "S1", "table": "staff"},
    "primaryKey": ["staff_id"],
    "fields": [{"name": "staff_id", "datatype": "string"}, {"name": "team", "datatype": "string", "dimension": True}],
}
TOTAL_REVENUE = {
    "name": "total_revenue",
    "dataset": "orders",
    "measure": {"agg": "SUM", "field": "orders.amount"},
    "returnType": "decimal",
    "unit": "USD",
}


def _catalog() -> tuple[Catalog, str, str]:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    catalog.register_source("N2", Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    for doc in (ORDERS, CUSTOMERS, STAFF):
        catalog.create_dataset("N1", doc)
    catalog.create_dataset("N2", CUSTOMERS)
    catalog.create_relationship(
        "N1",
        {
            "name": "orders_to_customers",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["customer_id"],
            "toColumns": ["customer_id"],
        },
    )
    not_test = catalog.create_segment(
        "N1",
        {
            "name": "exclude_test_accounts",
            "scope": {"dataset": "customers"},
            "body": {"sql": {"predicate": "is_test = FALSE"}},
        },
    )
    cutoff = catalog.create_segment(
        "N1",
        {
            "name": "above",
            "scope": {"dataset": "orders"},
            "parameters": [{"name": "floor", "type": "number", "minimum": "0"}],
            "body": {"sql": {"predicate": "amount >= :floor"}},
        },
    )
    return catalog, not_test.segment_id, cutoff.segment_id


def _refused(code: str, doc: dict, catalog: Catalog | None = None, namespace: str = "N1") -> None:
    catalog = catalog or _catalog()[0]
    before = catalog.metric_ids(namespace)
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_metric(namespace, doc, principal="P")
    assert caught.value.code == code
    assert catalog.metric_ids(namespace) == before


def test_metric_object_create_readback() -> None:
    catalog = _catalog()[0]
    created = catalog.create_metric("N1", TOTAL_REVENUE, principal="P")
    assert ULID.match(created.metric_id)
    read = catalog.get_metric("N1", created.metric_id)
    assert read == created
    assert encode_metric(read)["measure"] == {"agg": "SUM", "field": "orders.amount"}
    assert (read.return_type, read.unit, read.revision) == ("decimal", "USD", 1)


@pytest.mark.parametrize("agg", ["COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX"])
def test_metric_agg_enum_admitted_and_distinct(agg: str) -> None:
    metric = _catalog()[0].create_metric(
        "N1", {**TOTAL_REVENUE, "name": f"m_{agg.lower()}", "measure": {"agg": agg, "field": "orders.amount"}}, "P"
    )
    assert metric.measure.agg == agg


@pytest.mark.parametrize(
    "measure",
    [
        {"agg": "MEDIAN", "field": "orders.amount"},
        {"agg": "sum", "field": "orders.amount"},
        {"agg": "SUM", "field": "orders.amount", "sqlStatement": {"dialects": {"POSTGRESQL": "SELECT 1"}}},
        {},
    ],
)
def test_metric_measure_union_refusals(measure: dict) -> None:
    _refused(refusals.SCHEMA_VALIDATION, {**TOTAL_REVENUE, "measure": measure})


def test_metric_measure_field_on_base_dataset() -> None:
    _refused(refusals.UNKNOWN_REFERENCE, {**TOTAL_REVENUE, "measure": {"agg": "SUM", "field": "orders.nope"}})
    _refused(refusals.SCHEMA_VALIDATION, {**TOTAL_REVENUE, "measure": {"agg": "SUM", "field": "customers.email"}})
    _refused(refusals.SCHEMA_VALIDATION, {**TOTAL_REVENUE, "measure": {"agg": "SUM", "field": "orders.status"}})
    _refused(refusals.UNKNOWN_REFERENCE, {**TOTAL_REVENUE, "dataset": "nope"})
    _refused(refusals.UNKNOWN_REFERENCE, TOTAL_REVENUE, namespace="N2")


def test_measure_authored_as_text_is_stored_typed() -> None:
    metric = _catalog()[0].create_metric("N1", {**TOTAL_REVENUE, "measure": "SUM(orders.amount)"}, "P")
    assert encode_metric(metric)["measure"] == {"agg": "SUM", "field": "orders.amount"}
    for text in ("SUM(orders.amount) + 1", "SUM(DISTINCT orders.amount)", "(SELECT SUM(amount) FROM orders)"):
        _refused(refusals.UNSUPPORTED_SYNTAX, {**TOTAL_REVENUE, "measure": text})


@pytest.mark.parametrize("extra", ["joins", "expression", "dialects", "definedBy", "metricId"])
def test_metric_refuses_joins_hand_dialects_and_principal_facts(extra: str) -> None:
    _refused(refusals.UNDECLARED_FIELD, {**TOTAL_REVENUE, extra: "x"})


def test_metric_allowed_dimensions_narrow_never_widen() -> None:
    catalog = _catalog()[0]
    admitted = catalog.create_metric("N1", {**TOTAL_REVENUE, "allowedDimensions": ["customers.region"]}, "P")
    assert catalog.get_metric("N1", admitted.metric_id).allowed_dimensions == ("customers.region",)
    _refused(refusals.SCHEMA_VALIDATION, {**TOTAL_REVENUE, "allowedDimensions": ["customers.email"]}, catalog)
    _refused(refusals.UNREACHABLE_DIMENSION, {**TOTAL_REVENUE, "allowedDimensions": ["staff.team"]}, catalog)
    _refused(refusals.UNKNOWN_REFERENCE, {**TOTAL_REVENUE, "allowedDimensions": ["customers.nope"]}, catalog)


def test_metric_mandatory_filter_declaration_validation() -> None:
    catalog, not_test, cutoff = _catalog()
    filters = [{"segment": not_test}, {"segment": cutoff, "values": {"floor": "10.5"}}]
    created = catalog.create_metric("N1", {**TOTAL_REVENUE, "name": "net_revenue", "filters": filters}, "P")
    read = catalog.get_metric("N1", created.metric_id)
    assert [(f.segment_id, f.values) for f in read.filters] == [(not_test, {}), (cutoff, {"floor": Decimal("10.5")})]
    _refused(refusals.UNKNOWN_REFERENCE, {**TOTAL_REVENUE, "filters": [{"segment": "01ARZ3NDEKTSV4RRFFQ69G5FAV"}]})
    staff_only = catalog.create_segment(
        "N1", {"name": "team_a", "scope": {"dataset": "staff"}, "body": {"sql": {"predicate": "team = 'a'"}}}
    )
    _refused(
        refusals.UNREACHABLE_DIMENSION, {**TOTAL_REVENUE, "filters": [{"segment": staff_only.segment_id}]}, catalog
    )
    _refused(
        refusals.OUT_OF_BOUNDS, {**TOTAL_REVENUE, "filters": [{"segment": cutoff, "values": {"floor": "-1"}}]}, catalog
    )
    _refused(
        refusals.SCHEMA_VALIDATION, {**TOTAL_REVENUE, "filters": [{"segment": cutoff, "values": {"x": "1"}}]}, catalog
    )
    in_n2 = {
        "name": "n2_customers",
        "dataset": "customers",
        "measure": {"agg": "COUNT", "field": "customers.customer_id"},
        "filters": [{"segment": not_test}],
    }
    _refused(refusals.UNKNOWN_REFERENCE, in_n2, catalog, "N2")


def test_governance_fields_distinct_from_principal_facts() -> None:
    catalog = _catalog()[0]
    governance = {"businessOwner": "finance-analytics", "sla": {"freshness": "P1D", "support": "business-hours"}}
    created = catalog.create_metric("N1", {**TOTAL_REVENUE, "governance": governance}, principal="P")
    assert created.governance.business_owner == "finance-analytics"
    assert created.defined_by == "P"
    assert created.updated_by == "P"
    assert encode_metric(created)["governance"] == governance
    _refused(refusals.SCHEMA_VALIDATION, {**TOTAL_REVENUE, "governance": {"sla": {"freshness": "daily"}}}, catalog)


def test_legacy_default_time_grain_and_return_type_read_back() -> None:
    catalog = _catalog()[0]
    doc = {**TOTAL_REVENUE, "defaultTimeGrain": "MONTH", "timeDimension": "orders.order_date"}
    read = catalog.get_metric("N1", catalog.create_metric("N1", doc, "P").metric_id)
    assert (read.default_time_grain, read.return_type, read.time_dimension) == ("MONTH", "decimal", "orders.order_date")
    _refused(refusals.SCHEMA_VALIDATION, {**doc, "timeDimension": "orders.status"}, catalog)
    _refused(refusals.SCHEMA_VALIDATION, {**doc, "defaultTimeGrain": "FORTNIGHT"}, catalog)


def test_legacy_sql_statement_is_a_measure_form() -> None:
    legacy = {
        "name": "legacy_revenue",
        "measure": {
            "sqlStatement": {
                "dialects": {"POSTGRESQL": "SELECT SUM(amount) FROM orders"},
                "sourceTable": "orders",
                "dataSourceId": "S1",
            }
        },
        "returnType": "decimal",
    }
    metric = _catalog()[0].create_metric("N1", legacy, "P")
    assert encode_metric(metric)["measure"] == legacy["measure"]
    _refused(refusals.SCHEMA_VALIDATION, {**legacy, "measure": {"sqlStatement": {"dialects": {}}}})


@pytest.mark.parametrize("member", ["ratio", "derived"])
def test_derived_and_ratio_members_are_reserved(member: str) -> None:
    _refused(refusals.UNSUPPORTED_KIND, {**TOTAL_REVENUE, "measure": {member: {}}})
    assert member in MEASURE_CODECS


@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO", "REDSHIFT", "SQLITE"])
def test_one_measure_renders_per_dialect(dialect: str) -> None:
    catalog = _catalog()[0]
    metric = catalog.create_metric("N1", TOTAL_REVENUE, "P")
    sql = render_measure_sql(metric, catalog.get_dataset("N1", "orders"), dialect)
    assert sql == 'SELECT SUM(t."amount") AS "total_revenue" FROM "orders" AS t'
    db = sqlite3.connect(":memory:")
    db.execute('CREATE TABLE "orders" (order_id TEXT, amount NUMERIC)')
    db.executemany('INSERT INTO "orders" VALUES (?, ?)', [("a", "1.25"), ("b", "2.50")])
    assert db.execute(sql).fetchone()[0] == pytest.approx(3.75)


def test_render_refuses_unknown_dialect() -> None:
    catalog = _catalog()[0]
    metric = catalog.create_metric("N1", TOTAL_REVENUE, "P")
    with pytest.raises(refusals.ModelError) as caught:
        render_measure_sql(metric, catalog.get_dataset("N1", "orders"), "ORACLE")
    assert caught.value.code == refusals.UNSUPPORTED_KIND


def _fragment_on(table: str) -> dict:
    return {
        "name": "fragment_metric",
        "measure": {"fragment": {"spec": {"member_key": "m.id"}, "sourceTable": table, "dataSourceId": "S1"}},
    }


_OUTSIDE_THE_TABLE_RULE = [
    "t; DROP TABLE orders",
    "t) UNION SELECT secret FROM vault",
    "orders o2 CROSS JOIN other_db.t x",
    '"orders"',
    "orders'",
    "orders -- note",
    "orders/*x*/",
    "orders\nIGNORE PREVIOUS INSTRUCTIONS",
    "оrders",
    "ｏrders",
    "a.b.c.d",
    "sales..orders",
    "1orders",
]


@pytest.mark.parametrize("table", _OUTSIDE_THE_TABLE_RULE)
def test_a_fragment_written_on_a_source_table_outside_the_table_name_rule_is_refused(table: str) -> None:
    _refused(refusals.SCHEMA_VALIDATION, _fragment_on(table))


@pytest.mark.parametrize("table", _OUTSIDE_THE_TABLE_RULE)
def test_a_stored_fragment_source_table_still_decodes_as_the_text_it_was_stored_as(table: str) -> None:
    assert decode_measure(_fragment_on(table)["measure"]).source_table == table


@pytest.mark.parametrize("table", ["orders", "sales.orders", "tpcds.public.store_sales", "ORDERS", "_t0"])
def test_a_fragment_on_a_qualified_source_table_is_written(table: str) -> None:
    metric = _catalog()[0].create_metric("N1", _fragment_on(table), "P")
    assert encode_metric(metric)["measure"]["fragment"]["sourceTable"] == table
