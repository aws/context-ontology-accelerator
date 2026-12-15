# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What GET /evaluate-metrics/catalog tells a caller whose table or column grant restricts a table.

The catalog lists the datasets, relationships and entity identity that serve's Tier 1 matcher reads. A dataset appears
only when the caller may read its table and every column of its primary key, with the fields the caller may read; a
relationship appears only when both ends do and every column it joins on is readable. Whatever the grant hides, no
physical table, column or key name behind it shows up anywhere in the body. Main's catalog had no datasets, so the
only table and column names a caller learns are those of tables and columns it may read.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics.api import bulk_delete_metrics, create_metric, delete_metric, update_metric
from coa_serve.tier1.matcher_catalog import CatalogBody, matcher_view

from . import golden_compat as gc
from . import h2_recorder as h2
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_metric_authorization_matrix import CALLERS, FULL, ORDER, _send

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

SOURCE = gc.SQL_SOURCE["sourceId"]
ACCOUNTS = {
    "name": "accounts",
    "source": {"dataSourceId": SOURCE, "table": "crm.accounts"},
    "primaryKey": ["account_id"],
    "fields": [
        {"name": "account_id", "datatype": "string"},
        {"name": "owner_ref", "datatype": "string"},
        {"name": "region", "datatype": "string", "dimension": True, "filterable": True},
        {"name": "balance", "datatype": "decimal", "scale": 2},
    ],
}
OWNERS = {
    "name": "owners",
    "source": {"dataSourceId": SOURCE, "table": "crm.owners"},
    "primaryKey": ["owner_id"],
    "fields": [{"name": "owner_id", "datatype": "string"}, {"name": "full_name", "datatype": "string"}],
}
LINES = {
    "name": "lines",
    "source": {"dataSourceId": SOURCE, "table": "crm.lines"},
    "primaryKey": ["line_id", "seq"],
    "fields": [
        {"name": "line_id", "datatype": "string"},
        {"name": "seq", "datatype": "integer"},
        {"name": "units", "datatype": "integer"},
    ],
}
LINE = {"name": "line", "identity": {"kind": "SQL_KEY", "dataset": "lines", "key": ["line_id"]}}
PAY = {
    "name": "pay",
    "source": {"dataSourceId": SOURCE, "table": "crm.pay"},
    "primaryKey": ["pay_id"],
    "fields": [
        {"name": "pay_id", "datatype": "string"},
        {"name": "tenure", "datatype": "integer", "expr": {"column": "tenure_months"}, "dimension": True},
    ],
}
PAYEE = {
    "name": "payee",
    "identity": {"kind": "SQL_KEY", "dataset": "pay", "key": ["pay_id"]},
    "dimensions": ["pay.tenure"],
    "matching": {"subject": ["payees"], "numeric": ["tenure"]},
}
ACCOUNT_OWNER = {
    "name": "accounts_to_owners",
    "from": "accounts",
    "to": "owners",
    "cardinality": "MANY_TO_ONE",
    "fromColumns": ["owner_ref"],
    "toColumns": ["owner_id"],
}
ACCOUNT = {
    "name": "account",
    "identity": {"kind": "SQL_KEY", "dataset": "accounts", "key": ["account_id"]},
    "dimensions": ["accounts.region"],
}
OWNER = {"name": "owner", "identity": {"kind": "SQL_KEY", "dataset": "owners", "key": ["owner_id"]}}
EMEA = {
    "name": "emea_accounts",
    "scope": {"dataset": "accounts"},
    "absence": "no_row_or_edge",
    "body": {"sqlText": "region = 'EMEA'"},
}
BALANCE = {"name": "balance_total", "dataset": "accounts", "measure": {"agg": "SUM", "field": "accounts.balance"}}
COUNT = {"name": "account_count", "dataset": "accounts", "measure": {"agg": "COUNT", "field": "accounts.account_id"}}
DOCUMENTS = [
    ("dataset", ACCOUNTS),
    ("dataset", OWNERS),
    ("dataset", LINES),
    ("dataset", PAY),
    ("relationship", ACCOUNT_OWNER),
    ("entity", ACCOUNT),
    ("entity", OWNER),
    ("entity", LINE),
    ("entity", PAYEE),
    ("segment", EMEA),
    ("metric", BALANCE),
    ("metric", COUNT),
]
READER_METRICS = ["revenue", "total_revenue", "balance_total", "account_count", "emea_accounts"]
CRM_WORDS = ("crm.", "accounts", "owners", "owner_ref", "owner_id", "account_id", "balance", "region", "tenure")


@pytest.fixture(autouse=True)
def world(neptune) -> Iterator[None]:  # noqa: F811
    quiet = {"_get_opensearch": MagicMock(), "_get_eventbridge": MagicMock()}
    with (
        h2.built("sql-metrics-mixed"),
        patch.multiple(delete_metric, **quiet),
        patch.multiple(create_metric, **quiet),
        patch.multiple(update_metric, **quiet),
        patch.object(bulk_delete_metrics, "_get_opensearch", MagicMock()),
    ):
        documents = [("entity", ORDER), *DOCUMENTS]
        gc._load(gc.SQL_SOURCE, [{"kind": kind, "key": doc["name"], "document": doc} for kind, doc in documents])
        yield


def _catalog(**row: Any) -> dict[str, Any]:
    """The catalog body for an analyst who may view the source, under ``row``'s grant."""
    row = {"role": "data-analyst", "allowedMetrics": READER_METRICS, **row}
    authorizer = {"sub": "reader", "email": "reader@example.com", **FULL}
    with patch.dict(CALLERS, {"reader": (authorizer, row)}):
        answer = _send("reader", "GET", h2.EVALUATE + "/catalog")
    assert answer.status == 200, answer.response
    return answer.body


def _text(body: dict[str, Any]) -> str:
    return json.dumps(body, sort_keys=True)


def _names(body: dict[str, Any], key: str, member: str = "name") -> set[str]:
    return {item[member] for item in body[key]}


def _fields(body: dict[str, Any], dataset: str) -> set[str]:
    (found,) = [d for d in body["datasets"] if d["name"] == dataset]
    return {f["name"] for f in found["fields"]}


def test_an_unrestricted_caller_reads_the_whole_catalog() -> None:
    body = _catalog()
    assert _names(body, "datasets") == {"orders", "accounts", "owners", "lines", "pay"}
    assert _fields(body, "accounts") == {"account_id", "owner_ref", "region", "balance"}
    assert _names(body, "relationships") == {"accounts_to_owners"}
    assert {"account", "order", "owner", "line", "payee"} <= _names(body, "entities")
    assert _names(body, "segments") == {"emea_accounts"}
    assert {"balance_total", "account_count"} <= _names(body, "metrics")


def test_a_table_the_grant_does_not_allow_shows_no_trace_of_it() -> None:
    body = _catalog(tableAllowlist=["sales.orders", "public.orders"])
    assert _names(body, "datasets") == {"orders"}
    assert body["relationships"] == []
    assert not [word for word in CRM_WORDS if word in _text(body)], _text(body)


def test_a_denied_column_leaves_its_table_listed_without_that_column() -> None:
    body = _catalog(columnDenylist={"crm.accounts": ["balance"]})
    assert _fields(body, "accounts") == {"account_id", "owner_ref", "region"}
    assert {d["source"]["table"] for d in body["datasets"]} >= {"crm.accounts"}  # the table is one it may read
    assert "balance" not in _text(body)  # neither the column nor the metric that sums it
    assert _names(body, "relationships") == {"accounts_to_owners"}


def test_a_denied_key_column_drops_the_dataset_and_every_name_it_carries() -> None:
    body = _catalog(columnDenylist={"crm.accounts": ["account_id"]})
    assert _names(body, "datasets") == {"orders", "owners", "lines", "pay"}
    assert "account_id" not in _text(body)  # not as a field, a primary key, an entity key or a measure field
    assert "crm.accounts" not in _text(body)
    assert body["relationships"] == []  # one end is gone
    assert "account" not in _names(body, "entities")


def test_a_denied_key_leaves_the_metrics_its_table_still_shows_as_main_lists_them() -> None:
    body = _catalog(columnDenylist={"crm.accounts": ["account_id"]})
    assert "balance_total" in _names(body, "metrics")  # readable measure: listed as before, nothing about its table


def test_a_dataset_without_its_key_does_not_trouble_serve_s_decoder() -> None:
    body = _catalog(columnDenylist={"crm.accounts": ["account_id"]})
    decoded = CatalogBody.decode(body)
    assert {d.name for d in decoded.datasets("ns")} == {"orders", "owners", "lines", "pay"}
    assert matcher_view(decoded, "ns", "account") is None  # the entity is not listed either


def test_a_denied_part_of_a_composite_key_drops_the_dataset_though_the_entity_stays() -> None:
    body = _catalog(columnDenylist={"crm.lines": ["seq"]})
    assert "lines" not in _names(body, "datasets")
    assert "seq" not in _text(body) and "crm.lines" not in _text(body)
    assert "line" in _names(body, "entities")  # its own key `line_id` is readable
    assert matcher_view(CatalogBody.decode(body), "ns", "line") is None  # serve finds no member dataset: no view


def test_a_field_only_a_segment_and_an_entity_dimension_read_is_withheld_with_them() -> None:
    body = _catalog(columnDenylist={"crm.accounts": ["region"]})
    assert _fields(body, "accounts") == {"account_id", "owner_ref", "balance"}
    assert body["segments"] == []
    (account,) = [e for e in body["entities"] if e["name"] == "account"]
    assert account["dimensions"] == []
    assert "region" not in _text(body)


def test_a_denied_join_column_withholds_the_relationship_and_its_name() -> None:
    body = _catalog(columnDenylist={"crm.accounts": ["owner_ref"]})
    assert body["relationships"] == []
    assert "owner_ref" not in _text(body)
    assert _fields(body, "accounts") == {"account_id", "region", "balance"}


def test_a_denied_column_on_the_other_end_of_a_relationship_withholds_it_too() -> None:
    body = _catalog(columnDenylist={"crm.owners": ["owner_id"]})
    assert body["relationships"] == []
    assert "owners" not in _names(body, "datasets")  # its key is the denied column
    assert "owner_id" not in _text(body)


def test_a_metric_the_grant_hides_is_not_named_and_its_dataset_stays_for_the_objects_still_listed() -> None:
    """The metric grant hides governed definitions; a dataset is listed for the entity or segment that still reads it,
    with the fields the table grant allows (the names of those columns are the caller's to read)."""
    body = _catalog(allowedMetrics=["revenue", "emea_accounts"])
    assert "balance_total" not in _text(body) and "account_count" not in _text(body)
    assert _names(body, "metrics") == {"revenue"}
    assert "accounts" in _names(body, "datasets")  # the listed segment and the entity read it


def _matching(body: dict[str, Any], entity: str) -> dict[str, list[str]]:
    (found,) = [e for e in body["entities"] if e["name"] == entity]
    return found["matching"]


def test_an_entity_keeps_the_numeric_dimension_names_the_caller_may_read() -> None:
    body = _catalog()
    assert _matching(body, "payee") == {"subject": ["payees"], "numeric": ["tenure"]}
    assert _fields(body, "pay") == {"pay_id", "tenure"}


def test_a_denied_dimension_column_leaves_no_trace_in_the_entity_s_matching_hints() -> None:
    body = _catalog(columnDenylist={"crm.pay": ["tenure_months"]})  # the field `tenure` is column `tenure_months`
    assert "tenure" not in _text(body), _text(body)
    assert _matching(body, "payee")["numeric"] == []
    assert _fields(body, "pay") == {"pay_id"}


def test_a_schema_blind_caller_denied_the_column_learns_no_field_name_from_the_hints() -> None:
    blind = {"canViewSource": "false", "canViewOntology": "false"}
    row = {"role": "data-analyst", "allowedMetrics": READER_METRICS, "columnDenylist": {"crm.pay": ["tenure_months"]}}
    with patch.dict(CALLERS, {"blind": ({"sub": "blind", "email": "blind@example.com", **blind}, row)}):
        answer = _send("blind", "GET", h2.EVALUATE + "/catalog")
    assert answer.status == 200, answer.response
    assert "tenure" not in _text(answer.body), _text(answer.body)
    assert _matching(answer.body, "payee")["numeric"] == []


def test_a_numeric_hint_naming_a_field_of_another_dataset_stays_only_with_a_readable_dimension() -> None:
    body = _catalog(columnDenylist={"crm.accounts": ["region"]})
    assert _matching(body, "payee")["numeric"] == ["tenure"]  # its own dimension is readable
    assert "region" not in _text(body)


def test_a_dataset_nothing_listed_reads_is_not_listed() -> None:
    body = _catalog(allowedMetrics=["revenue"])
    assert _names(body, "segments") == set() and "balance_total" not in _text(body)
    assert "owners" in _names(body, "datasets")  # the entity `owner` is not governed by the metric grant


def test_a_caller_denied_two_columns_of_one_table_sees_the_rest() -> None:
    body = _catalog(columnDenylist={"crm.accounts": ["balance", "region"]})
    assert _fields(body, "accounts") == {"account_id", "owner_ref"}
    assert "balance" not in _text(body) and "region" not in _text(body)


@pytest.mark.parametrize(
    "grant",
    [
        {"tableAllowlist": ["sales.orders"]},
        {"columnDenylist": {"crm.accounts": ["account_id"]}},
        {"columnDenylist": {"crm.accounts": ["owner_ref"]}},
        {"columnDenylist": {"crm.accounts": ["balance", "region"]}},
    ],
    ids=["table", "key", "join-column", "two-columns"],
)
def test_no_name_a_grant_hides_comes_back_through_a_metric_a_segment_or_a_relationship(grant: dict[str, Any]) -> None:
    body = _catalog(**grant)
    denied = {c for cols in grant.get("columnDenylist", {}).values() for c in cols}
    for column in denied:
        assert column not in _text(body), (column, _text(body))
    if "tableAllowlist" in grant:
        assert not [word for word in CRM_WORDS if word in _text(body)]
