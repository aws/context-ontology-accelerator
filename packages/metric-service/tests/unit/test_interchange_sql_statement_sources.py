# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SQL-statement metrics of an Ossie file, exported and imported.

A SQL-statement metric names its own source (``sqlStatement.dataSourceId``): the export writes it in the metric's
COA extension when the metric has an exact Ossie dialect, and in the model extension when it has none. The export
registers the sources its records name, so these metrics are read; a record it still cannot read is a reported
loss, never silently left out. Clients first: the exporter's real file imports into an empty namespace.

On import, every source a file names, a SQL-statement metric's included, must be
registered in the target namespace: one that is not, or is another namespace's, is a 404 before anything is
written, as a dataset's is; one that is registered imports even when no dataset names it.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import ossie
from coa_metrics.api import evaluate_metrics
from coa_metrics.governed_store import NeptuneEnvelopeStore, governed_request
from coa_metrics.neptune_client import MetricDefinition, MetricDialect, MetricNeptuneClient
from coa_metrics.source_status import PERMISSIVE_ENV

from .governed_fixtures import AFFINITY, EXPORT_NATIVE, GRAPH_SOURCE, NAMESPACES, SQL_DOCUMENTS, SQL_SOURCE
from .interchange_fixtures import dispatch
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_interchange_routes import EXPORT_OSSIE, IMPORT_NATIVE, IMPORT_OSSIE

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

LEDGER_SOURCE = {"sourceId": "ledger_db", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}


def _statement_metric(key: str, dialects: dict[str, str], table: str, source: str) -> dict[str, Any]:
    statement = {"dialects": dialects, "sourceTable": table, "dataSourceId": source}
    return {"kind": "metric", "key": key, "document": {"name": key, "measure": {"sqlStatement": statement}}}


SNOWFLAKE_AND_TRINO = _statement_metric(
    "order_count",
    {"SNOWFLAKE": "SELECT COUNT(*) FROM sales.orders", "TRINO": "SELECT COUNT(*) FROM orders"},
    "sales.orders",
    "orders_db",
)
TRINO_ONLY = _statement_metric("order_total", {"TRINO": "SELECT SUM(amount) FROM orders"}, "sales.orders", "orders_db")
LEDGER_ONLY = _statement_metric(
    "ledger_balance", {"SNOWFLAKE": "SELECT SUM(balance) FROM gl.ledger"}, "gl.ledger", "ledger_db"
)
LEDGER_BY_ID = {**LEDGER_ONLY, "key": "01JLEDGERBALANCE0000000000"}
BIG_ORDERS = {
    "kind": "segment",
    "key": "big_orders",
    "document": {
        "name": "big_orders",
        "scope": {"dataset": "orders"},
        "absence": "no_row_or_edge",
        "body": {"sqlText": "amount > 100"},
    },
}


class _Sources:
    """The sources registry, keyed by namespace and id as the deployed table is."""

    def __init__(self, items: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.items = items

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return await self.get_source(namespace, data_source_id)

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        item = self.items.get((namespace, data_source_id), {})
        return {**item, "status": item.get("status", "APPROVED")} if item else {}  # a verified source

    async def namespace_exists(self, namespace: str) -> bool:
        return namespace in NAMESPACES


REGISTRY = _Sources(
    {(ns, s["sourceId"]): s for ns in ("N1", "N3") for s in (SQL_SOURCE, LEDGER_SOURCE, GRAPH_SOURCE)}
    | {("N1", "n1_only_db"): {"sourceId": "n1_only_db", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}}
)


def _send(
    method: str, resource: str, namespace: str, body: object = None, query: dict[str, str] | None = None
) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": namespace},
        "queryStringParameters": query,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with patch.object(evaluate_metrics, "_sources_registry", return_value=REGISTRY):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _write(namespace: str, metric: MetricDefinition, principal: str = "coa-demo@example.com") -> None:
    """A fragment metric as the one writer stores it: a governed envelope (its source registered as a SQL source)."""
    catalog = Catalog(store=NeptuneEnvelopeStore([namespace]), require_segment_semantics=False)
    catalog.register_source(namespace, Source(metric.data_source_id, "sql", "TRINO"))
    catalog.create_metric(namespace, governed_request(metric), principal)


def _load(namespace: str, source_id: str, documents: list[dict[str, Any]]) -> None:
    body = {"dataSourceId": source_id, "documents": documents, "loss": []}
    status, answer = _send(
        "POST", "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents", namespace, body
    )
    assert status == 200, answer


def _exported(namespace: str = "N1") -> str:
    status, body = _send("GET", EXPORT_OSSIE, namespace)
    assert status == 200, body
    return str(body["content"])


def _reimports_unchanged(text: str) -> None:
    status, report = _send("POST", IMPORT_OSSIE, "N3", {"content": text})
    assert status == 200, report
    assert _exported("N3") == text.replace('"N1"', '"N3"')


def _synthesized_orders(reasons: set[tuple[str, str]]) -> bool:
    return bool({("dataset:orders", "synthesized_dataset"), ("dataset:sales.orders", "synthesized_dataset")} & reasons)


def _statements(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Each SQL-statement payload of an Ossie document, with the extension that holds it, as (ext, data) pairs."""
    found = []
    for ext in doc.get("custom_extensions", []) + [e for m in doc.get("metrics", []) for e in m["custom_extensions"]]:
        if ext["vendor_name"] != ossie.VENDOR:
            continue
        data = json.loads(ext["data"])
        for metric in data.get("metrics", []) + [data.get("metric", {})]:
            statement = metric.get("measure", {}).get("sqlStatement") or metric.get("sqlStatement")
            if statement is not None:
                found.append({"ext": ext, "data": data, "statement": statement})
    return found


def _with_statement_source(text: str, statement_text: str, source_id: str) -> str:
    """The file with ``source_id`` as the source of the SQL-statement metric whose SQL contains ``statement_text``."""
    doc = ossie.load(text)
    edited = [item for item in _statements(doc) if statement_text in json.dumps(item["statement"]["dialects"])]
    assert len(edited) == 1, edited
    edited[0]["statement"]["dataSourceId"] = source_id
    edited[0]["ext"]["data"] = json.dumps(edited[0]["data"])
    return ossie.dump(doc)


def test_the_exporter_writes_a_sql_statement_metric_in_both_places() -> None:
    _load("N1", "orders_db", [*SQL_DOCUMENTS, SNOWFLAKE_AND_TRINO, TRINO_ONLY])
    doc = ossie.load(_exported())
    names = {m["name"] for m in doc["metrics"]}
    assert "order_count" in names and "order_total" not in names  # TRINO has no exact Ossie dialect
    assert sorted(item["statement"]["dataSourceId"] for item in _statements(doc)) == ["orders_db", "orders_db"]


def test_the_exporter_s_real_file_with_sql_statement_metrics_imports_into_an_empty_namespace() -> None:
    _load("N1", "orders_db", [*SQL_DOCUMENTS, SNOWFLAKE_AND_TRINO, TRINO_ONLY])
    text = _exported()
    assert len(_statements(ossie.load(text))) == 2
    _reimports_unchanged(text)


def test_an_export_reports_a_metric_whose_source_is_no_longer_registered_by_its_name() -> None:
    _load("N1", "orders_db", SQL_DOCUMENTS)
    _load("N1", "ledger_db", [LEDGER_BY_ID])
    with patch.dict(REGISTRY.items):
        del REGISTRY.items[("N1", "ledger_db")]
        status, body = _send("GET", EXPORT_OSSIE, "N1")
    assert status == 200, body
    assert "ledger_balance" not in body["content"]
    (loss,) = body["losses"]
    assert (loss["object"], loss["reason"]) == ("metric:ledger_balance", "unregistered_source"), body
    assert "'ledger_db'" in loss["message"] and "or the sources registry did not answer" in loss["message"], loss


def _main_metric(name: str, **extra: Any) -> MetricDefinition:
    """A metric as Create metric writes it: legacy triples, not a governed record."""
    fields: dict[str, Any] = {
        "description": f"console {name}",
        "data_source_id": "orders_db",
        "source_table": "sales.orders",
        "expression_dialects": [MetricDialect(dialect="TRINO", expression=f"SELECT COUNT(*) AS {name} FROM orders")],
        "defined_by": "coa-demo@example.com",
    }
    return MetricDefinition(name=name, **(fields | extra))


def _create_in_the_legacy_store(namespace: str) -> None:
    client = MetricNeptuneClient()
    client.create_metric(namespace, _main_metric("console_count"))
    fragment = FragmentSpec(member_key="m.id")
    metric = _main_metric("console_fragment", expression_dialects=[], fragment=fragment)
    _write(namespace, metric)


def test_a_legacy_store_sql_metric_is_exported_and_a_fragment_metric_is_a_named_loss() -> None:
    """Reader-first: by default a metric-store SQL metric is in the file through the metric view, and a fragment
    metric is a reported loss, so the previous release imports the file. Nothing is left out silently."""
    _load("N1", "orders_db", [*SQL_DOCUMENTS, SNOWFLAKE_AND_TRINO])
    _create_in_the_legacy_store("N1")
    status, body = _send("GET", EXPORT_OSSIE, "N1")
    assert status == 200, body
    legacy = {
        (loss["object"], loss["reason"]): loss["message"]
        for loss in body["losses"]
        if loss["reason"] in ("legacy_metric", "fragment_metric")
    }
    assert set(legacy) == {("metric:console_fragment", "fragment_metric")}
    assert all("Export OSI" in message for message in legacy.values()), legacy
    assert "console_count" in body["content"] and "order_count" in body["content"]


def test_a_graph_only_namespace_s_refusal_names_its_legacy_store_fragment_metrics() -> None:
    _load("N1", GRAPH_SOURCE["sourceId"], AFFINITY["documents"])
    fragment = _main_metric("console_fragment", expression_dialects=[], fragment=FragmentSpec("m.id"))
    _write("N1", fragment)
    status, body = _send("GET", EXPORT_OSSIE, "N1")
    assert (status, body["code"]) == (400, "graph_only_namespace"), body
    assert "console_fragment" in body["message"], body


def test_a_legacy_store_sql_metric_makes_a_graph_namespace_exportable() -> None:
    """With a metric-store SQL metric the namespace has something relational, so the SQL half exports."""
    _load("N1", GRAPH_SOURCE["sourceId"], AFFINITY["documents"])
    _create_in_the_legacy_store("N1")
    status, body = _send("GET", EXPORT_OSSIE, "N1")
    assert status == 200, body
    reasons = {(loss["object"], loss["reason"]) for loss in body["losses"]}
    assert ("metric:console_fragment", "fragment_metric") in reasons
    assert _synthesized_orders(reasons), reasons
    assert "console_count" in body["content"]


WITH_FRAGMENTS = {"fragmentMetrics": "true"}


def _fragment_metric(doc: dict[str, Any], name: str) -> dict[str, Any]:
    """The record the export's native metric ``name`` carries in its COA entry (``fragmentMetric``)."""
    (metric,) = [m for m in doc["metrics"] if m["name"] == name]
    (entry,) = [json.loads(e["data"]) for e in metric["custom_extensions"] if e["vendor_name"] == "COA"]
    record: dict[str, Any] = json.loads(entry["fragmentMetric"])
    return {**record, "_expression": metric["expression"]["dialects"]}


def _legacy_losses(body: dict[str, Any]) -> list[tuple[str, str]]:
    return [(x["object"], x["reason"]) for x in body["losses"] if x["reason"] in ("legacy_metric", "fragment_metric")]


def test_with_fragment_metrics_a_legacy_store_sql_and_fragment_metric_are_both_in_the_file() -> None:
    """On the opt-in: a metric-store SQL metric is in the file through the metric view, and a fragment
    metric as its member count with its record in the COA entry. Neither is a loss."""
    _load("N1", "orders_db", [*SQL_DOCUMENTS, SNOWFLAKE_AND_TRINO])
    _create_in_the_legacy_store("N1")
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    assert _legacy_losses(body) == [], body["losses"]
    doc = ossie.load(body["content"])
    ossie.validate(doc)
    record = _fragment_metric(doc, "console_fragment")
    assert (record["sourceTable"], record["fragment"]["memberKey"]) == ("sales.orders", "m.id"), record
    assert "console_count" in body["content"] and "order_count" in body["content"]


def test_with_fragment_metrics_a_graph_namespace_s_fragment_metric_exports_on_a_synthesized_dataset() -> None:
    """A fragment metric is something Ossie holds, so the namespace is not graph-only: the file is valid Ossie, with
    a keyless dataset written from the metric's table (a reported loss) and the metric counted on it."""
    _load("N1", GRAPH_SOURCE["sourceId"], AFFINITY["documents"])
    fragment = _main_metric("console_fragment", expression_dialects=[], fragment=FragmentSpec("m.id"))
    _write("N1", fragment)
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    doc = ossie.load(body["content"])
    ossie.validate(doc)
    assert [d["name"] for d in doc["datasets"]] == ["orders"]
    assert ("dataset:orders", "synthesized_dataset") in {(x["object"], x["reason"]) for x in body["losses"]}
    assert _legacy_losses(body) == [], body["losses"]
    record = _fragment_metric(doc, "console_fragment")
    assert record["_expression"] == [{"dialect": "ANSI_SQL", "expression": "COUNT(DISTINCT orders.id)"}], record
    counted_field = record["_expression"][0]["expression"].removeprefix("COUNT(DISTINCT orders.").removesuffix(")")
    assert counted_field in {field["name"] for field in doc["datasets"][0]["fields"]}


@pytest.mark.parametrize(
    ("stored_column", "member_column", "field"),
    [("oid", "oid", "order_id"), ("order", "order", "order_id"), ("oid", "order", "order"), ("oid", "id", "id")],
)
def test_fragment_count_reads_the_declared_member_field_on_a_governed_table(
    stored_column: str, member_column: str, field: str
) -> None:
    documents = deepcopy(SQL_DOCUMENTS)
    documents[0]["document"]["fields"][0]["expr"] = {"column": stored_column}
    _load("N1", "orders_db", documents)
    _write("N1", _main_metric("members", expression_dialects=[], fragment=FragmentSpec(f"m.{member_column}")))
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    doc = ossie.load(body["content"])
    assert not [loss for loss in body["losses"] if loss["reason"] == "fragment_member_field_conflict"]
    fields = {item["name"]: item for item in doc["datasets"][0]["fields"]}
    sql_name = '"order"' if field == "order" else field
    assert _fragment_metric(doc, "members")["_expression"][0]["expression"] == f"COUNT(DISTINCT orders.{sql_name})"
    assert fields[field]["expression"]["dialects"][0]["expression"] == (
        f'"{member_column}"' if member_column in {"order", "oid"} else member_column
    )
    with patch.dict("os.environ", {PERMISSIVE_ENV: "true"}):
        status, report = _send("POST", IMPORT_OSSIE, "N3", {"content": body["content"]})
    assert status == 200, report
    assert ossie.load(_exported("N3"))["datasets"] == ossie.load(_exported("N1"))["datasets"]


@pytest.mark.parametrize(
    ("stored_column", "member_column", "counted_field"),
    [("order_id", "ORDER_ID", "order_id"), ("oid", "order_id", "order_id_2"), ("oid", "ORDER_ID", "ORDER_ID_2")],
)
def test_fragment_member_field_clashes_round_trip(stored_column: str, member_column: str, counted_field: str) -> None:
    documents = deepcopy(SQL_DOCUMENTS)
    documents[0]["document"]["fields"][0]["expr"] = {"column": stored_column}
    _load("N1", "orders_db", documents)
    _write("N1", _main_metric("members", expression_dialects=[], fragment=FragmentSpec(f"m.{member_column}")))
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    doc = ossie.load(body["content"])
    record = _fragment_metric(doc, "members")
    assert record["fragment"]["memberKey"] == f"m.{member_column}"
    assert record["_expression"][0]["expression"] == f"COUNT(DISTINCT orders.{counted_field})"
    conflicts = [loss for loss in body["losses"] if loss["reason"] == "fragment_member_field_conflict"]
    if counted_field.endswith("_2"):
        assert len(conflicts) == 1 and conflicts[0]["object"] == "metric:members"
        assert conflicts[0]["message"] == (
            f"dataset 'orders' already uses {member_column!r}; field {counted_field!r} reads the member column"
        )
    else:
        assert not conflicts
    fields = {f["name"]: f for f in doc["datasets"][0]["fields"]}
    physical = fields[counted_field]["expression"]["dialects"][0]["expression"]
    assert physical == (stored_column if counted_field == "order_id" else member_column)
    with patch.dict("os.environ", {PERMISSIVE_ENV: "true"}):
        status, report = _send("POST", IMPORT_OSSIE, "N3", {"content": body["content"]})
    assert status == 200, report
    status, rebuilt = _send("GET", EXPORT_OSSIE, "N3", query=WITH_FRAGMENTS)
    assert status == 200, rebuilt
    assert _fragment_metric(ossie.load(rebuilt["content"]), "members") == record
    assert ossie.load(_exported("N3"))["datasets"] == ossie.load(_exported("N1"))["datasets"]


@pytest.mark.parametrize("primary_key", [["order_id"], []], ids=["keyed", "keyless"])
def test_fragments_reusing_a_suffixed_member_field_each_report_the_clash(primary_key: list[str]) -> None:
    dataset = deepcopy(SQL_DOCUMENTS[0])
    dataset["document"]["primaryKey"] = primary_key
    dataset["document"]["fields"][0]["expr"] = {"column": "oid"}
    _load("N1", "orders_db", [dataset])
    for name in ("first_count", "second_count"):
        _write("N1", _main_metric(name, expression_dialects=[], fragment=FragmentSpec("m.order_id")))
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    doc = ossie.load(body["content"])
    for name in ("first_count", "second_count"):
        assert _fragment_metric(doc, name)["_expression"][0]["expression"] == "COUNT(DISTINCT orders.order_id_2)"
    assert [loss for loss in body["losses"] if loss["reason"] == "fragment_member_field_conflict"] == [
        {
            "object": f"metric:{name}",
            "path": "fragment.memberKey",
            "reason": "fragment_member_field_conflict",
            "message": "dataset 'orders' already uses 'order_id'; field 'order_id_2' reads the member column",
        }
        for name in ("first_count", "second_count")
    ]


@pytest.mark.parametrize("payload", [{"fragmentMemberOnly": False}, {"fragmentMemberOnly": True, "filterable": True}])
def test_tampered_fragment_member_marker_refuses_import_atomically(payload: dict[str, object]) -> None:
    _load("N1", "orders_db", SQL_DOCUMENTS)
    _fragment_on("sales.orders", "members")
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    doc = ossie.load(body["content"])
    field = next(f for f in doc["datasets"][0]["fields"] if f["name"] == "id")
    field["custom_extensions"][0]["data"] = json.dumps(payload)
    before = NeptuneEnvelopeStore(["N3"]).snapshot()
    status, error = _send("POST", IMPORT_OSSIE, "N3", {"content": ossie.dump(doc)})
    assert (status, error["code"]) == (400, "schema_validation")
    assert "fragmentMemberOnly must be true and stand alone" in error["message"]
    assert NeptuneEnvelopeStore(["N3"]).snapshot() == before


def test_synthesized_fragment_member_quotes_reserved_column() -> None:
    _write("N1", _main_metric("members", expression_dialects=[], fragment=FragmentSpec("m.order")))
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    doc = ossie.load(body["content"])
    assert doc["datasets"][0]["fields"][0]["expression"]["dialects"][0]["expression"] == '"order"'
    assert _fragment_metric(doc, "members")["_expression"][0]["expression"] == 'COUNT(DISTINCT orders."order")'


def test_with_fragment_metrics_a_graph_namespace_exports_its_sql_and_fragment_metrics() -> None:
    """With metric-store metrics the namespace has something relational, so the SQL half exports, and on
    the opt-in the fragment metric with it."""
    _load("N1", GRAPH_SOURCE["sourceId"], AFFINITY["documents"])
    _create_in_the_legacy_store("N1")
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    ossie.validate(ossie.load(body["content"]))
    reasons = {(loss["object"], loss["reason"]) for loss in body["losses"]}
    assert _legacy_losses(body) == [], body["losses"]
    assert _synthesized_orders(reasons), reasons
    assert "console_count" in body["content"] and "console_fragment" in body["content"]


def _fragment_on(table: str, name: str) -> None:
    fragment = FragmentSpec(member_key="t.id")
    metric = _main_metric(name, expression_dialects=[], fragment=fragment, source_table=table)
    _write("N1", metric)


def test_with_fragment_metrics_dataset_names_stay_unique_and_only_the_fragments_tables_are_added() -> None:
    """A governed dataset holds ``orders`` (sales.orders). A fragment metric on a table no dataset holds adds
    that table's dataset, named in full where its short name is taken; the metric-store SQL metrics' tables are
    not added, so the export of the namespace's other objects is as without the fragment metrics."""
    _load("N1", "orders_db", [*SQL_DOCUMENTS, SNOWFLAKE_AND_TRINO])
    MetricNeptuneClient().create_metric("N1", _main_metric("console_count", source_table="public.customers"))
    _, before = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    _fragment_on("brand_new_table", "f_new")
    _fragment_on("other.orders", "f_other_orders")
    _fragment_on("sales.orders", "f_held")
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    doc = ossie.load(body["content"])
    ossie.validate(doc)
    names = [d["name"] for d in doc["datasets"]]
    assert len(names) == len(set(names)), names
    added = {(d["name"], d["source"]) for d in doc["datasets"]} - {
        (d["name"], d["source"]) for d in ossie.load(before["content"])["datasets"]
    }
    assert added == {("brand_new_table", "brand_new_table"), ("other.orders", "other.orders")}, added
    synthesized = {x["object"] for x in body["losses"] if x["reason"] == "synthesized_dataset"}
    assert synthesized - {x["object"] for x in before["losses"] if x["reason"] == "synthesized_dataset"} == {
        "dataset:brand_new_table",
        "dataset:other.orders",
    }
    counted = {
        m["name"]: m["expression"]["dialects"][0]["expression"] for m in doc["metrics"] if m["name"].startswith("f_")
    }
    assert counted == {
        "f_held": "COUNT(DISTINCT orders.id)",
        "f_new": "COUNT(DISTINCT brand_new_table.id)",
        "f_other_orders": 'COUNT(DISTINCT "other.orders".id)',
    }, counted


@pytest.mark.parametrize("with_governed", [True, False])
def test_fragment_members_on_one_table_in_two_sources_use_their_own_datasets(with_governed: bool) -> None:
    if with_governed:
        documents = deepcopy(SQL_DOCUMENTS)
        documents[0]["document"]["fields"][0]["expr"] = {"column": "oid"}
        _load("N1", "orders_db", documents)
    for name, source, column in [("orders_count", "orders_db", "oid"), ("ledger_count", "ledger_db", "order_id")]:
        _write(
            "N1",
            _main_metric(name, expression_dialects=[], data_source_id=source, fragment=FragmentSpec(f"m.{column}")),
        )
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    doc = ossie.load(body["content"])
    datasets = {json.loads(d["custom_extensions"][0]["data"])["dataSourceId"]: d for d in doc["datasets"]}
    assert set(datasets) == {"orders_db", "ledger_db"}
    expected = {"orders_db": "orders" if with_governed else "sales.orders_2", "ledger_db": "sales.orders"}
    assert {source: dataset["name"] for source, dataset in datasets.items()} == expected
    for name, source, field in [
        ("orders_count", "orders_db", "order_id" if with_governed else "oid"),
        ("ledger_count", "ledger_db", "order_id"),
    ]:
        dataset = datasets[source]
        assert field in {item["name"] for item in dataset["fields"]}
        reference = f'"{dataset["name"]}"' if "." in dataset["name"] else dataset["name"]
        sql_field = '"oid"' if field == "oid" else field
        assert _fragment_metric(doc, name)["_expression"][0]["expression"] == f"COUNT(DISTINCT {reference}.{sql_field})"

    with patch.dict("os.environ", {PERMISSIVE_ENV: "true"}):
        status, report = _send("POST", IMPORT_OSSIE, "N3", {"content": body["content"]})
    assert status == 200, report
    status, rebuilt = _send("GET", EXPORT_OSSIE, "N3", query=WITH_FRAGMENTS)
    assert status == 200, rebuilt
    restored = ossie.load(rebuilt["content"])
    assert restored["datasets"] == doc["datasets"]
    for name in ("orders_count", "ledger_count"):
        assert _fragment_metric(restored, name) == _fragment_metric(doc, name)


def test_fragment_count_quotes_a_reserved_dataset_name() -> None:
    _fragment_on("sales.order", "orders_count")
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    doc = ossie.load(body["content"])
    assert [d["name"] for d in doc["datasets"]] == ["order"]
    assert _fragment_metric(doc, "orders_count")["_expression"][0]["expression"] == 'COUNT(DISTINCT "order".id)'


def test_one_table_under_two_sources_exports_by_default_as_before() -> None:
    """Metric-store SQL metrics only, two reading public.orders through two sources: Ossie needs a dataset, so the
    export writes one per table and source, each spelled in full, as before fragment metrics travelled in Ossie. The
    opt-in answers the same, and a fragment metric on another table only adds that table."""
    client = MetricNeptuneClient()
    client.create_metric("N1", _main_metric("orders_here", source_table="public.orders"))
    client.create_metric("N1", _main_metric("orders_there", source_table="public.orders", data_source_id="ledger_db"))
    status, body = _send("GET", EXPORT_OSSIE, "N1")
    assert status == 200, body
    doc = ossie.load(body["content"])
    ossie.validate(doc)
    assert [(d["name"], d["source"]) for d in doc["datasets"]] == [("public.orders", "public.orders")] * 2
    assert _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS) == (status, body)
    _fragment_on("brand_new_table", "f_new")
    status, body = _send("GET", EXPORT_OSSIE, "N1", query=WITH_FRAGMENTS)
    assert status == 200, body
    tables = sorted(d["source"] for d in ossie.load(body["content"])["datasets"])
    assert tables == ["brand_new_table", "public.orders", "public.orders"]


def test_the_fragment_metrics_query_value_is_true_or_false() -> None:
    _load("N1", "orders_db", SQL_DOCUMENTS)
    for value in ("true", "false"):
        assert _send("GET", EXPORT_OSSIE, "N1", query={"fragmentMetrics": value})[0] == 200
    status, body = _send("GET", EXPORT_OSSIE, "N1", query={"fragmentMetrics": "yes"})
    assert (status, body) == (400, {"message": "fragmentMetrics must be 'true' or 'false'"})


def test_a_field_segment_keeps_its_absence_so_the_exporter_s_file_reimports() -> None:
    _load("N1", "orders_db", [*SQL_DOCUMENTS, BIG_ORDERS])
    text = _exported()
    _reimports_unchanged(text)


@pytest.mark.parametrize(
    "item",
    [{"kind": "segment", "document": {}}, {"kind": "widget", "key": "w", "document": {}}, "not an item"],
)
def test_a_malformed_coa_native_item_is_a_400_not_a_retry(item: object) -> None:
    _load("N1", GRAPH_SOURCE["sourceId"], AFFINITY["documents"])
    doc = json.loads(_send("GET", EXPORT_NATIVE, "N1")[1]["content"])
    doc["documents"].append(item)
    status, body = _send("POST", IMPORT_NATIVE, "N3", {"content": json.dumps(doc)})
    assert (status, body.get("code")) == (400, "invalid_shape"), body


class _UnavailableSources(_Sources):
    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return await self.get_source(namespace, data_source_id)

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        raise ConnectionError("registry down")


@pytest.mark.parametrize("route", [EXPORT_OSSIE, EXPORT_NATIVE])
def test_an_export_is_a_503_when_the_sources_registry_is_unavailable(route: str) -> None:
    _load("N1", "orders_db", SQL_DOCUMENTS)
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_UnavailableSources(REGISTRY.items)):
        response = dispatch(
            {"httpMethod": "GET", "resource": route, "pathParameters": {"namespaceId": "N1"}, "body": None}, None
        )
    assert response["statusCode"] == 503, response


@pytest.mark.parametrize("statement_text", ["COUNT(*)", "SUM(amount)"])  # in the metric's extension; the model's
def test_an_unregistered_sql_statement_source_is_refused_and_nothing_is_written(statement_text: str) -> None:
    _load("N1", "orders_db", [*SQL_DOCUMENTS, SNOWFLAKE_AND_TRINO, TRINO_ONLY])
    text = _exported()
    status, body = _send("POST", IMPORT_OSSIE, "N3", {"content": _with_statement_source(text, statement_text, "nope")})
    assert status == 404 and "'nope'" in body["message"] and "N3" in body["message"], body
    assert _send("POST", IMPORT_OSSIE, "N3", {"content": text})[0] == 200  # nothing was left behind


def test_a_source_of_another_namespace_is_refused() -> None:
    _load("N1", "orders_db", [*SQL_DOCUMENTS, SNOWFLAKE_AND_TRINO])
    text = _with_statement_source(_exported(), "COUNT(*)", "n1_only_db")
    status, body = _send("POST", IMPORT_OSSIE, "N3", {"content": text})
    assert status == 404 and "'n1_only_db'" in body["message"], body


def test_a_sql_statement_source_no_dataset_names_imports_when_registered_here() -> None:
    _load("N1", "orders_db", SQL_DOCUMENTS)
    _load("N1", "ledger_db", [LEDGER_ONLY])
    text = _exported()
    assert [item["statement"]["dataSourceId"] for item in _statements(ossie.load(text))] == ["ledger_db"]
    _reimports_unchanged(text)


@pytest.mark.parametrize(("source_id", "status"), [("nope", 404), ("n1_only_db", 404), ("ledger_db", 200)])
def test_a_coa_native_file_s_sql_statement_metric_needs_its_source_registered_here(source_id: str, status: int) -> None:
    _load("N1", GRAPH_SOURCE["sourceId"], AFFINITY["documents"])
    doc = json.loads(_send("GET", EXPORT_NATIVE, "N1")[1]["content"])
    metric = json.loads(json.dumps(LEDGER_ONLY))
    metric["document"]["measure"]["sqlStatement"]["dataSourceId"] = source_id
    doc["documents"].append(metric)
    before = repr(NeptuneEnvelopeStore(["N3"]).snapshot())
    answer = _send("POST", IMPORT_NATIVE, "N3", {"content": json.dumps(doc)})
    assert answer[0] == (400 if status == 200 else status), answer
    if status == 404:
        assert f"'{source_id}'" in answer[1]["message"], answer
    else:
        assert answer[1]["code"] == "sql_in_coa_native", answer
    assert repr(NeptuneEnvelopeStore(["N3"]).snapshot()) == before
