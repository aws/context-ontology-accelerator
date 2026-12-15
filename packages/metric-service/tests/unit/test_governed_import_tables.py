# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A dataset naming a table its source's catalog lacks is refused on import and validation alike.

It is the gate the create and update routes of the older metric store run on a metric's ``sourceTable``
(``source_status.check_source_table_exists``): refused when the absence is proven (the catalog was read, lists tables
for the source, and no unambiguous approved table resolves), accepted when there is nothing to prove, a 503 when the
catalog is configured but cannot be read.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics, governed_tables
from coa_metrics.lookups import DataSourceLookup

from .golden_compat import GRAPH_SOURCE, SQL_METRICS, SQL_SOURCE
from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

IMPORT_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
VALIDATE_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents&dryRun=true"
SOURCE_ID = SQL_SOURCE["sourceId"]


class _Catalog(DataSourceLookup):
    """A source's catalog: the tables it lists, those of them approved, and whether the read worked."""

    def __init__(self, listed: set[str], approved: set[str] | None = None, readable: bool = True) -> None:
        self._listed = {t.lower() for t in listed}
        self._approved = {t.lower() for t in (listed if approved is None else approved)}
        self._readable = readable

    def table_exists(self, data_source_id: str, table_name: str) -> bool:
        return table_name.lower() in self._approved

    def catalog_available(self, data_source_id: str) -> bool:
        return self._readable

    def known_tables(self, data_source_id: str) -> set[str]:
        return set(self._listed) if self._readable else set()


def _send(
    route: str,
    lookup: DataSourceLookup | None,
    documents: list[dict[str, Any]] = SQL_METRICS,
    source: dict[str, Any] = SQL_SOURCE,
) -> Any:
    source = {"status": "APPROVED", **source}  # the registry row of an approved source, as the create gate reads it
    body = {"dataSourceId": source["sourceId"], "documents": documents, "loss": []}
    event = {
        "httpMethod": "POST",
        "resource": route,
        "pathParameters": {"namespaceId": "N1"},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({source["sourceId"]: source})),
        patch.object(
            governed_tables,
            "build_validation_lookup",
            **({"side_effect": lookup} if isinstance(lookup, Exception) else {"return_value": lookup}),
        ),
    ):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def test_a_table_the_catalog_lists_without_it_is_refused_by_import_and_validation() -> None:
    catalog = _Catalog({"sales.customers", "sales.invoices"})
    status, body = _send(IMPORT_ROUTE, catalog)
    assert (status, body["code"]) == (400, "invalid_dataset"), body
    assert "dataset 'orders'" in body["message"] and "sales.orders" in body["message"], body
    assert "sales.customers" in body["message"], "the message names what the catalog does know"
    validated = _send(VALIDATE_ROUTE, catalog)
    assert validated[0] == 200 and validated[1]["valid"] is False and validated[1]["code"] == "invalid_dataset"


def test_the_refusal_is_the_create_gate_s_own_message() -> None:
    from coa_metrics.source_status import check_source_table_exists

    catalog = _Catalog({"sales.customers"})
    gate = check_source_table_exists("N1", SOURCE_ID, "sales.orders", data_source_lookup=catalog)
    refusal = governed_tables.table_refusal("N1", SQL_METRICS, SOURCE_ID, catalog)
    assert gate is not None and refusal is not None and refusal.message == f"dataset 'orders': {gate}"


def test_a_refused_import_writes_nothing() -> None:
    assert _send(IMPORT_ROUTE, _Catalog({"sales.customers"}))[0] == 400
    status, body = _send(IMPORT_ROUTE, _Catalog({"sales.orders"}))
    assert (status, body["imported"]) == (200, len(SQL_METRICS)), body


def test_a_table_the_catalog_lists_is_imported_and_validated() -> None:
    catalog = _Catalog({"sales.orders"})
    assert _send(VALIDATE_ROUTE, catalog) == (200, {"valid": True})
    assert _send(IMPORT_ROUTE, catalog)[0] == 200


def test_a_name_in_another_case_is_the_same_table() -> None:
    assert _send(VALIDATE_ROUTE, _Catalog({"SALES.Orders"})) == (200, {"valid": True})


def test_a_table_listed_but_not_approved_is_refused_as_on_create() -> None:
    status, body = _send(IMPORT_ROUTE, _Catalog({"sales.orders", "sales.customers"}, approved={"sales.customers"}))
    assert (status, body["code"]) == (400, "invalid_dataset"), body
    assert "not approved" in body["message"], body


@pytest.mark.parametrize(
    "lookup",
    [None, _Catalog(set())],
    ids=["no-catalog-provisioned", "empty-catalog"],
)
def test_an_absence_that_cannot_be_proven_does_not_block(lookup: DataSourceLookup | None) -> None:
    assert _send(VALIDATE_ROUTE, lookup) == (200, {"valid": True})
    assert _send(IMPORT_ROUTE, lookup)[0] == 200


def test_a_catalog_that_cannot_be_read_is_a_503_not_a_silent_accept() -> None:
    status, body = _send(IMPORT_ROUTE, _Catalog({"sales.customers"}, readable=False))
    assert status == 503 and body["message"].startswith("Data source validation is unavailable"), body
    assert _send(VALIDATE_ROUTE, _Catalog({"sales.customers"}, readable=False))[0] == 503


def test_a_graph_dataset_has_no_table_to_check() -> None:
    graph = [
        {
            "kind": "dataset",
            "key": "people",
            "document": {
                "name": "people",
                "source": {"dataSourceId": "g", "graphClass": "http://example.com/Person"},
                "primaryKey": [],
                "fields": [],
            },
        }
    ]
    assert governed_tables.table_refusal("N1", graph, lookup=_Catalog({"other"})) is None


def test_only_datasets_are_checked() -> None:
    metrics_only = [d for d in SQL_METRICS if d["kind"] != "dataset"]
    assert governed_tables.table_refusal("N1", metrics_only, lookup=_Catalog({"other"})) is None


def test_a_dataset_on_another_source_is_left_to_the_catalog_s_own_refusal() -> None:
    other = json.loads(json.dumps(SQL_METRICS))
    other[0]["document"]["source"]["dataSourceId"] = "elsewhere"
    status, body = _send(IMPORT_ROUTE, _Catalog({"sales.customers"}), other)
    assert (status, body["code"]) == (400, "invalid_dataset"), body
    assert "not registered here" in body["message"] and "sales.customers" not in body["message"], body


def test_a_dataset_naming_both_a_table_and_a_graph_class_is_a_shape_refusal_not_a_table_one() -> None:
    both = json.loads(json.dumps(SQL_METRICS))
    both[0]["document"]["source"]["graphClass"] = "http://example.com/Order"
    status, body = _send(IMPORT_ROUTE, _Catalog({"sales.customers"}), both)
    assert (status, body["code"]) == (400, "schema_validation"), body


def test_a_malformed_table_name_is_a_shape_refusal_not_a_missing_table() -> None:
    bad = json.loads(json.dumps(SQL_METRICS))
    bad[0]["document"]["source"]["table"] = "sales orders; drop"
    status, body = _send(IMPORT_ROUTE, _Catalog({"sales.customers"}), bad)
    assert (status, body["code"]) == (400, "schema_validation"), body


def test_a_table_declared_twice_is_looked_up_once() -> None:
    calls: list[str] = []

    class _Counting(_Catalog):
        def table_exists(self, data_source_id: str, table_name: str) -> bool:
            calls.append(table_name)
            return super().table_exists(data_source_id, table_name)

    twice = json.loads(json.dumps(SQL_METRICS[:1])) * 2
    assert governed_tables.table_refusal("N1", twice, SOURCE_ID, _Counting({"sales.orders"})) is None
    assert calls == ["sales.orders"]


# ── The source the write names: the create gate's own check, on the registry row ────────────────────────────────


@pytest.mark.parametrize(
    ("status", "words"),
    [("REJECTED", "has status 'REJECTED'"), ("", "has status 'UNKNOWN'")],
    ids=["not-approved", "no-status"],
)
def test_a_source_the_create_gate_would_refuse_is_refused_by_import_and_validation(status: str, words: str) -> None:
    source = {**SQL_SOURCE, "status": status}
    status_code, body = _send(IMPORT_ROUTE, _Catalog({"sales.orders"}), source=source)
    validated = _send(VALIDATE_ROUTE, _Catalog({"sales.orders"}), source=source)
    assert (status_code, body["code"]) == (400, "invalid_dataset") and words in body["message"], body
    assert validated[1]["valid"] is False and words in validated[1]["message"], validated


def test_an_approved_graph_source_passes_the_source_check() -> None:
    graph = {**GRAPH_SOURCE, "status": "APPROVED"}
    assert governed_tables.source_refusal("N1", {graph["sourceId"]: graph}) is None


def test_a_refused_source_after_the_import_checks_leaves_the_store_as_it_was() -> None:
    from coa_metrics.governed_store import NeptuneEnvelopeStore

    before = repr(NeptuneEnvelopeStore(["N1"]).snapshot())
    assert _send(IMPORT_ROUTE, _Catalog({"sales.orders"}), source={**SQL_SOURCE, "status": "REJECTED"})[0] == 400
    assert repr(NeptuneEnvelopeStore(["N1"]).snapshot()) == before


def test_a_catalog_outage_does_not_put_its_error_text_in_the_503() -> None:
    from coa_metrics.source_status import SourceValidationUnavailableError

    status, body = _send(IMPORT_ROUTE, SourceValidationUnavailableError("arn:aws:dynamodb:x"))  # type: ignore[arg-type]
    assert status == 503 and "arn:aws" not in body["message"], body


def test_the_write_gate_s_catalog_reads_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_common.metadata_store import reader
    from coa_metrics import data_source_lookup_factory, source_status

    seen: dict[str, Any] = {}
    monkeypatch.setattr(data_source_lookup_factory, "build_data_source_lookup", lambda ns, **kw: seen.update(kw))
    source_status.build_validation_lookup("N1")
    config = seen["boto_config"]
    assert config is reader.VALIDATION_READ_CONFIG
    assert config.read_timeout <= 5 and config.retries["total_max_attempts"] <= 2


def test_the_smus_client_builds_its_datazone_client_with_the_bounded_config() -> None:
    """botocore's attempt count is total_max_attempts on the client (max_attempts would count retries)."""
    from coa_common.metadata_store import reader
    from coa_common.metadata_store.smus import SMUSClient

    client = SMUSClient(domain_id="d", region_name="us-east-1", config=reader.VALIDATION_READ_CONFIG)
    applied = client._client.meta.config
    assert applied.read_timeout == 4 and applied.connect_timeout == 2
    assert applied.retries["total_max_attempts"] == 2


def test_a_bounded_lookup_hands_its_config_to_every_catalog_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_common.metadata_store import reader
    from coa_metrics import lookups

    calls: list[Any] = []
    monkeypatch.setattr(lookups, "read_asset_names_for_datasource", lambda *a, **kw: calls.append(kw) or {"s.t": "a1"})
    monkeypatch.setattr(lookups, "read_table_for_asset", lambda *a, **kw: calls.append(kw))
    lookup = lookups.SmusCatalogDataSourceLookup(
        domain_id="d",
        project_id="p",
        namespace_id="N1",
        datasources_table="t",
        boto_config=reader.VALIDATION_READ_CONFIG,
    )
    lookup.table_exists("ds", "s.t")
    assert calls and all(c == {"boto_config": reader.VALIDATION_READ_CONFIG} for c in calls), calls


@pytest.mark.parametrize("route", [IMPORT_ROUTE, VALIDATE_ROUTE])
def test_import_and_validate_report_the_same_first_refusal(route: str) -> None:
    """A dataset with a bad field datatype and a missing table: the import's own check answers first on both routes."""
    both = json.loads(json.dumps(SQL_METRICS))
    both[0]["document"]["fields"][0]["datatype"] = "nonsense"
    status, body = _send(route, _Catalog({"sales.customers"}), both)
    code = body["code"]
    assert code == "schema_validation", body


def test_a_table_dataset_on_a_graph_source_never_reads_the_catalog() -> None:
    class _Unreadable(_Catalog):
        def catalog_available(self, data_source_id: str) -> bool:
            raise AssertionError("the catalog was read for a dataset the import refuses on its form")

    graph_source = {**GRAPH_SOURCE}
    table_on_graph = json.loads(json.dumps(SQL_METRICS))
    table_on_graph[0]["document"]["source"]["dataSourceId"] = graph_source["sourceId"]
    status, body = _send(IMPORT_ROUTE, _Unreadable({"x"}), table_on_graph, graph_source)
    assert (status, body["code"]) == (400, "schema_validation"), body


def test_a_refused_table_after_the_write_leaves_the_store_as_it_was() -> None:
    from coa_metrics.governed_store import NeptuneEnvelopeStore

    before = repr(NeptuneEnvelopeStore(["N1"]).snapshot())
    assert _send(IMPORT_ROUTE, _Catalog({"sales.customers"}))[0] == 400
    assert repr(NeptuneEnvelopeStore(["N1"]).snapshot()) == before
