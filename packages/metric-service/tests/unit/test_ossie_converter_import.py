# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""F1 §5.7: another tool's Ossie 0.2 file imports what COA can store, and names what it cannot.

A foreign document (no COA extension) is read by the rules in ossie_foreign.py. Table names take 1 to 3
parts, bare or quoted. Key and join columns become column fields. A dataset without a key is stored without one.
A bare column is read from any SQL dialect, and a vendor dialect is never read. A metric may name a column its field
holds. Every item COA cannot store is a named loss. Nothing is half-imported: without ``acceptLosses`` a file with a
loss is refused (the first lost item's own refusal) and lists every loss, and nothing is stored. With it, the rest
is stored and the losses go on the report. COA's own documents import exactly as before (the  golden suite).
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from coa_common.governed_model.catalog import Catalog
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from . import golden_compat as gc

pytestmark = pytest.mark.unit

SOURCE = gc.SQL_SOURCE["sourceId"]


def _ansi(expression: str, dialect: str = "ANSI_SQL") -> dict[str, Any]:
    return {"dialects": [{"dialect": dialect, "expression": expression}]}


def _field(name: str, expression: str | None = None, dialect: str = "ANSI_SQL", **more: Any) -> dict[str, Any]:
    return {"name": name, "expression": _ansi(expression or name, dialect), **more}


def _dataset(name: str, source: str, *fields: dict[str, Any], key: list[str] | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {"name": name, "source": source, "fields": list(fields)}
    return {**doc, "primary_key": key} if key is not None else doc


def _doc(*datasets: dict[str, Any], **more: Any) -> str:
    return yaml.safe_dump({"version": "0.2.0", "name": "foreign", "datasets": list(datasets), **more})


def _import(text: str, *, accept: bool | None = None, source: str | None = SOURCE) -> tuple[int, Any, dict[str, Any]]:
    body: dict[str, Any] = {"content": text}
    if source is not None:
        body["dataSourceId"] = source
    if accept is not None:
        body["acceptLosses"] = accept
    with gc.local_store():
        status, answer = gc.send("POST", gc.ROUTES["ossie"], body)
        stored = gc._stored()
    return status, answer, stored


def _documents(stored: dict[str, Any], kind: str) -> dict[str, dict[str, Any]]:
    return {d["document"]["name"]: d["document"] for d in stored["governed"]["documents"] if d["kind"] == kind}


def _lost(answer: dict[str, Any]) -> set[str]:
    return {loss["object"] for loss in answer["losses"]}


# -- table names -------------------------------------------------------------------------


def test_quoted_and_three_part_table_names_import_without_loss() -> None:
    text = _doc(
        _dataset("orders", "`ecommerce`.`orders`", _field("id"), key=["id"]),
        _dataset("customers", "MINIMAL.PUBLIC.CUSTOMERS", _field("id"), key=["id"]),
        _dataset("users", "public.users", _field("id"), key=["id"]),
        _dataset("sales", '"Sales"."Orders"', _field("id"), key=["id"]),
    )
    status, answer, stored = _import(text)
    assert status == 200, answer
    tables = {name: d["source"]["table"] for name, d in _documents(stored, "dataset").items()}
    assert tables == {
        "orders": "ecommerce.orders",
        "customers": "MINIMAL.PUBLIC.CUSTOMERS",
        "users": "public.users",
        "sales": "Sales.Orders",
    }
    assert answer["losses"] == []
    quoted = {c["object"] for c in answer["conversions"] if c["reason"] == "quoted_table_name"}
    assert quoted == {"dataset:orders", "dataset:sales"}


def test_quoted_aggregate_fields_in_foreign_files_import_as_measures() -> None:
    text = _doc(
        _dataset("orders", "public.orders", _field("id"), _field("amount", datatype="Decimal"), key=["id"]),
        metrics=[
            {"name": "revenue", "expression": _ansi('SUM("orders"."amount")')},
            {"name": "members", "expression": _ansi('COUNT(DISTINCT "orders".id)')},
        ],
    )
    status, answer, stored = _import(text)
    assert status == 200 and not answer["losses"], answer
    assert {name: metric["measure"] for name, metric in _documents(stored, "metric").items()} == {
        "revenue": {"agg": "SUM", "field": "orders.amount"},
        "members": {"agg": "COUNT_DISTINCT", "field": "orders.id"},
    }


def test_a_four_part_name_or_a_quoted_part_that_is_not_an_identifier_is_not_a_table() -> None:
    text = _doc(
        _dataset("orders", "a.b.c.d", _field("id"), key=["id"]),
        _dataset("spaced", "`my table`", _field("id"), key=["id"]),
        _dataset("kept", "public.kept", _field("id"), key=["id"]),
    )
    status, answer, stored = _import(text, accept=True)
    assert status == 200, answer
    assert set(_documents(stored, "dataset")) == {"kept"}
    assert _lost(answer) == {"dataset:orders", "dataset:spaced"}


# -- nothing is half-imported --------------------------------------------------------------

_ONE_LOSS = _doc(
    _dataset("orders", "public.orders", _field("id"), _field("amount", datatype="Decimal"), key=["id"]),
    metrics=[
        {"name": "revenue", "expression": _ansi("SUM(orders.amount)")},
        {"name": "native_only", "expression": _ansi("sum ( [orders::amount] )", "THOUGHTSPOT")},
    ],
)


def test_without_accept_losses_a_file_with_a_loss_is_refused_names_every_loss_and_stores_nothing() -> None:
    status, answer, stored = _import(_ONE_LOSS)
    assert status == 400
    # The first lost item's own refusal, as the import gives it today.
    assert answer["code"] == "unsupported_syntax"
    assert answer["message"] == "measure text '' is outside the measure grammar"
    assert [(loss["object"], loss["reason"]) for loss in answer["losses"]] == [
        ("metric:native_only", "metric_not_stored")
    ]
    assert stored["governed"]["documents"] == []


def test_accept_losses_false_is_the_same_as_leaving_it_out() -> None:
    assert _import(_ONE_LOSS, accept=False)[:2] == _import(_ONE_LOSS)[:2]


def test_with_accept_losses_the_rest_is_stored_and_every_loss_is_on_the_report() -> None:
    status, answer, stored = _import(_ONE_LOSS, accept=True)
    assert status == 200, answer
    assert set(_documents(stored, "metric")) == {"revenue"}
    assert [(loss["object"], loss["reason"], loss["message"]) for loss in answer["losses"]] == [
        ("metric:native_only", "metric_not_stored", "measure text '' is outside the measure grammar")
    ]


def test_accept_losses_must_be_a_boolean() -> None:
    status, answer, _ = _import(_ONE_LOSS, accept="yes")  # type: ignore[arg-type]
    assert (status, answer["message"]) == (400, "acceptLosses must be a boolean")


def test_a_file_with_no_loss_needs_no_flag() -> None:
    text = _doc(_dataset("orders", "public.orders", _field("id"), key=["id"]))
    assert _import(text)[0] == 200


# -- keys, fields and metrics ----------------------------------------------------------------


def test_key_and_join_columns_that_are_not_fields_become_column_fields() -> None:
    text = _doc(
        _dataset("orders", "s.orders", _field("order_id"), key=["order_id"]),
        _dataset("customers", "s.customers", _field("customer_name"), key=["customer_id"]),
        relationships=[
            {
                "name": "orders_to_customers",
                "from": "orders",
                "to": "customers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
            }
        ],
    )
    status, answer, stored = _import(text)
    assert status == 200, answer
    datasets = _documents(stored, "dataset")
    assert {f["name"] for f in datasets["customers"]["fields"]} == {"customer_name", "customer_id"}
    assert {f["name"] for f in datasets["orders"]["fields"]} == {"order_id", "customer_id"}
    assert set(_documents(stored, "relationship")) == {"orders_to_customers"}
    added = {c["object"] for c in answer["conversions"] if c["reason"] == "key_column_field"}
    assert added == {"field:customers.customer_id", "field:orders.customer_id"}


def test_a_dataset_without_a_primary_key_is_stored_without_one_and_has_no_entity() -> None:
    status, answer, stored = _import(_doc(_dataset("events", "s.events", _field("kind"))))
    assert status == 200, answer
    assert _documents(stored, "dataset")["events"]["primaryKey"] == []
    assert _documents(stored, "entity") == {}
    assert {c["object"] for c in answer["conversions"] if c["reason"] == "no_primary_key"} == {"dataset:events"}


def test_a_bare_column_is_read_from_another_sql_dialect_and_a_vendor_dialect_never() -> None:
    text = _doc(
        _dataset(
            "orders",
            "s.orders",
            _field("id", dialect="BIGQUERY"),
            _field("store_name", '"STORE_NM"', dialect="SNOWFLAKE"),
            _field("delivered", "orders.status == 'delivered'", dialect="HOLISTICS_AQL"),
            _field("code", "[orders::code]", dialect="THOUGHTSPOT"),
            _field("day", "CAST(created_at AS DATE)", dialect="BIGQUERY"),
            key=["id"],
        )
    )
    status, answer, stored = _import(text, accept=True)
    assert status == 200, answer
    fields = {
        f["name"]: f.get("expr", {}).get("column", f["name"]) for f in _documents(stored, "dataset")["orders"]["fields"]
    }
    assert fields == {"id": "id", "store_name": "STORE_NM"}
    assert _lost(answer) == {"field:orders.delivered", "field:orders.code", "field:orders.day"}


def test_a_metric_may_name_the_column_its_field_holds_and_an_untyped_sum_target_is_numeric() -> None:
    text = _doc(
        _dataset("orders", "schema.table", _field("revenue", "amount")),
        metrics=[{"name": "revenue", "expression": _ansi("SUM(orders.amount)")}],
    )
    status, answer, stored = _import(text)
    assert status == 200, answer
    assert _documents(stored, "metric")["revenue"]["measure"] == {"agg": "SUM", "field": "orders.revenue"}
    (revenue,) = _documents(stored, "dataset")["orders"]["fields"]
    assert (revenue["datatype"], revenue["expr"]) == ("decimal", {"column": "amount"})


def test_a_metric_on_a_column_no_field_holds_adds_that_column_as_a_field() -> None:
    text = _doc(
        _dataset("orders", "public.orders", _field("id"), key=["id"]),
        metrics=[{"name": "total_amount", "expression": _ansi("SUM(orders.amount)")}],
    )
    status, answer, stored = _import(text)
    assert status == 200, answer
    amount = next(f for f in _documents(stored, "dataset")["orders"]["fields"] if f["name"] == "amount")
    assert amount["datatype"] == "decimal"
    assert {c["object"] for c in answer["conversions"] if c["reason"] == "metric_column_field"} == {
        "field:orders.amount"
    }


def test_a_grammar_metric_in_another_sql_dialect_is_read() -> None:
    text = _doc(
        _dataset("orders", "s.orders", _field("id"), _field("created_at", datatype="DateTime"), key=["id"]),
        metrics=[{"name": "last_created", "expression": _ansi("MAX(orders.created_at)", "BIGQUERY")}],
    )
    status, answer, stored = _import(text)
    assert status == 200, answer
    assert _documents(stored, "metric")["last_created"]["measure"] == {"agg": "MAX", "field": "orders.created_at"}


def test_a_query_source_is_a_named_loss_until_the_compiler_can_place_a_derived_table() -> None:
    text = _doc(
        _dataset("users", "SELECT * FROM public.users WHERE deleted_at IS NULL", _field("id"), key=["id"]),
        _dataset("orders", "public.orders", _field("id"), key=["id"]),
    )
    status, answer, stored = _import(text, accept=True)
    assert status == 200, answer
    assert set(_documents(stored, "dataset")) == {"orders"}
    (loss,) = answer["losses"]
    assert (loss["object"], loss["reason"]) == ("dataset:users", "dataset_not_stored")


# -- the real converter outputs (the  golden suite's upstream inputs) ---------------------

_CONVERTERS: dict[str, dict[str, set[str]]] = {
    "ossie-0.2-upstream-dbt-derived-metric-nested.yaml": {
        "dataset": {"orders"},
        "relationship": set(),
        "metric": {"revenue", "cost", "expenses"},
        "lost": {"metric:gross_profit", "metric:net_profit"},
    },
    "ossie-0.2-upstream-thoughtspot-minimal.yaml": {
        "dataset": {"orders", "customers"},
        "relationship": {"orders_to_customers"},
        "metric": set(),
        "lost": {"metric:total_order_amount"},
    },
    "ossie-0.2-upstream-cube-fixtureA.yaml": {
        "dataset": {"orders"},
        "relationship": set(),
        "metric": {"orders__count", "total_amount"},
        "lost": {
            "field:orders.is_large",
            "dataset:users",
            "relationship:orders_to_users",
            "metric:completed_amount",
            "metric:avg_order_value",
            "metric:users__count",
            "metric:cities",
        },
    },
    "ossie-0.2-upstream-thoughtspot-tpcds.yaml": {
        "dataset": {"store_sales", "date_dim", "customer", "item", "store"},
        "relationship": {
            "store_sales_to_date",
            "store_sales_to_customer",
            "store_sales_to_item",
            "store_sales_to_store",
        },
        "metric": set(),
        "lost": {
            "field:customer.customer_full_name",
            "dataset:store_returns_sv",
            "relationship:store_returns_sv_to_store",
            "relationship:store_returns_sv_to_store_sales",
            "relationship:store_returns_sv_to_item",
            *(
                f"metric:{m}"
                for m in (
                    "total_sales",
                    "total_profit",
                    "customer_lifetime_value",
                    "sales_by_brand",
                    "store_productivity",
                    "total_return_quantity",
                    "avg_price_adjustment",
                    "profit_margin",
                    "prior_period_profit",
                )
            ),
        },
    },
    "ossie-0.2-upstream-holistics-ecommerce.yaml": {
        "dataset": {"ecommerce_orders", "order_items", "products", "merchants", "cities", "reporting__calendar"},
        "relationship": {"order_items_to_ecommerce_orders", "order_items_to_products", "products_to_merchants"},
        "metric": {"ecommerce_orders__last_created_at", "cities__upstream_measure"},
        "lost": {
            "field:ecommerce_orders.created_date",
            "field:ecommerce_orders.created_month",
            "field:ecommerce_orders.delivered",
            "dataset:ecommerce_users",
            "field:order_items.item_value",
            "field:cities.in_vietnam",
            "dataset:delivered_orders",
            "relationship:ecommerce_orders_to_ecommerce_users",
            "relationship:merchants_to_cities",
            "relationship:delivered_orders_to_ecommerce_users",
            "relationship:merchants_to_ecommerce_users",
            "relationship:ecommerce_orders_to_reporting__calendar",
            *(
                f"metric:{m}"
                for m in (
                    "ecommerce_orders__count_orders",
                    "ecommerce_orders__delivered_orders",
                    "ecommerce_users__count_users",
                    "order_items__total_quantity",
                    "order_items__custom_total_quantity",
                    "cities__downstream_measure",
                    "total_revenue",
                    "count_orders",
                    "revenue_share_of_all_merchants",
                )
            ),
        },
    },
}


@pytest.mark.parametrize("name", sorted(_CONVERTERS))
def test_a_converter_file_stores_what_coa_can_express_once_its_losses_are_accepted(name: str) -> None:
    expected = _CONVERTERS[name]
    status, answer, stored = _import((gc.INPUTS / name).read_text(), accept=True)
    assert status == 200, answer
    for kind in ("dataset", "relationship", "metric"):
        assert set(_documents(stored, kind)) == expected[kind], kind
    assert _lost(answer) == expected["lost"]


@pytest.mark.parametrize("name", sorted(_CONVERTERS))
def test_a_converter_file_with_losses_is_refused_without_the_flag_and_previews_them(name: str) -> None:
    status, answer, stored = _import((gc.INPUTS / name).read_text())
    assert status == 400
    assert _lost(answer) == _CONVERTERS[name]["lost"]
    assert stored["governed"]["documents"] == []


# -- a key-less dataset's metrics at evaluation ------------------------


class _Executor:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, sql: str, **_: Any) -> Any:
        self.calls.append(sql)
        raise AssertionError("a refused call must not execute")


def test_a_metric_over_a_dataset_stored_without_a_key_is_refused_by_name_at_evaluation() -> None:
    text = _doc(
        _dataset("orders", "s.orders", _field("amount", datatype="Decimal"), _field("customer_id")),
        _dataset("customers", "s.customers", _field("customer_id"), key=["customer_id"]),
        relationships=[
            {
                "name": "orders_to_customers",
                "from": "orders",
                "to": "customers",
                "from_columns": ["customer_id"],
                "to_columns": ["customer_id"],
            }
        ],
        metrics=[{"name": "revenue", "expression": _ansi("SUM(orders.amount)")}],
    )
    executor = _Executor()
    firewall = SQLFirewall(cedar_authorizer=NullCedarAuthorizer())
    with (
        gc.local_store(),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=firewall),
    ):
        status, answer = gc.send("POST", gc.ROUTES["ossie"], {"content": text, "dataSourceId": SOURCE})
        assert status == 200, answer
        call = {"entity": "customers_entity", "metrics": ["revenue"]}
        status, answer = gc.send("POST", "/namespaces/{namespaceId}/evaluate-metrics", call)
    assert status == 200
    assert answer == {
        "status": "refused",
        "code": "missing_declaration",
        "message": "metric 'revenue': its dataset 'orders' has no primary key, which the metric needs",
        "answerExecutions": 0,
    }
    assert executor.calls == []


def test_a_computed_field_imports_without_the_flag_and_is_listed_on_the_report() -> None:
    """The one loss today's import accepts, never silent."""
    text = _doc(_dataset("orders", "s.orders", _field("id"), _field("day", "CAST(created_at AS DATE)"), key=["id"]))
    status, answer, stored = _import(text)
    assert status == 200, answer
    assert set(_documents(stored, "dataset")) == {"orders"}
    assert answer["losses"] == [
        {
            "object": "field:orders.day",
            "path": "expression",
            "reason": "computed_field",
            "message": "a computed field is not stored as a field",
        }
    ]


def test_a_coa_native_column_with_a_trailing_newline_is_refused() -> None:
    """A foreign document's expression is read trimmed (``day``); a COA-native one's must be the whole identifier."""
    native = [{"vendor_name": "COA", "data": json.dumps({"dataSourceId": SOURCE})}]
    dataset = _dataset("orders", "s.orders", _field("id"), _field("day", "day\n"), key=["id"])
    status, answer, stored = _import(_doc({**dataset, "custom_extensions": native}))
    assert (status, answer["code"]) == (400, "schema_validation"), answer
    assert "day.expr.column must be a name" in answer["message"] and stored["governed"]["documents"] == []


# -- Import edge cases ---------------------------------------------------------------

_DBT = [{"vendor_name": "DBT", "data": '{"meta": {"x": 1}}'}]


def _dbt() -> list[dict[str, str]]:
    return [dict(item) for item in _DBT]  # a fresh copy each time: a shared one is dumped as a YAML alias


def _carried_after(text: str, paths: list[str]) -> tuple[int, dict[str, Any], dict[str, list[Any]]]:
    with gc.local_store():
        status, answer = gc.send(
            "POST", gc.ROUTES["ossie"], {"content": text, "dataSourceId": SOURCE, "acceptLosses": True}
        )
        catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([gc.NAMESPACE]), require_segment_semantics=False)
        return status, answer, {p: catalog.carried(gc.NAMESPACE, p) for p in paths}


def test_a_lost_item_keeps_none_of_its_vendor_extensions() -> None:
    """Only a stored object carries its vendor items; a later object of the same name inherits nothing."""
    dupes = _dataset("dupes", "s.dupes", {**_field("id"), "custom_extensions": _dbt()}, _field("id"), key=["id"])
    ford = _dataset(
        "ford",
        "s.ford",
        {**_field("id"), "custom_extensions": _dbt()},
        {**_field("big", "amount > 5"), "custom_extensions": _dbt()},
        key=["id"],
    )
    text = _doc({**dupes, "custom_extensions": _dbt()}, {**ford, "custom_extensions": _dbt()})
    paths = ["dataset:dupes", "field:dupes.id", "field:ford.big", "dataset:ford", "field:ford.id"]
    status, answer, carried = _carried_after(text, paths)
    assert status == 200, answer
    assert {"dataset:dupes", "field:ford.big"} <= _lost(answer)
    assert carried == {
        "dataset:dupes": [],
        "field:dupes.id": [],
        "field:ford.big": [],
        "dataset:ford": _DBT,
        "field:ford.id": _DBT,
    }


def test_a_standard_member_naming_coa_does_not_make_a_foreign_file_coa_s_own() -> None:
    """Only a custom extension's vendor_name decides; an ai_context member saying "COA" is just text."""
    text = _doc(
        _dataset("users", "SELECT * FROM public.users", _field("id"), key=["id"]),
        _dataset("orders", "public.orders", _field("id"), key=["id"]),
        ai_context={"instructions": "x", "vendor_name": "COA"},
    )
    status, answer, stored = _import(text, accept=True)
    assert status == 200, answer
    assert set(_documents(stored, "dataset")) == {"orders"}
    assert _lost(answer) == {"dataset:users"}
