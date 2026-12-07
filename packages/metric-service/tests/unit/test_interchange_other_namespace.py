# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An Ossie or COA-native export of namespace A imports into another namespace B.

Every exported dataset names its source by A's id. The export now also names each source it references
(``sources``: id, name and sub-type), and the import resolves each one in B: the same id when B registers it (so a
same-namespace import is unchanged), else the one source of B with that name and sub-type. The documents are then
rewritten to B's ids and imported all or nothing, keeping ids. A source that resolves to none or to several is
refused before any write, naming it; so is an id B already holds.
"""

from __future__ import annotations

import copy
import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model.catalog import Catalog
from coa_metrics import coa_native, ossie
from coa_metrics.api import evaluate_metrics
from coa_metrics.governed_store import NeptuneEnvelopeStore, fragment_definitions
from coa_metrics.neptune_client import MetricDefinition

from . import golden_compat as gc
from .governed_fixtures import AFFINITY, SQL_DOCUMENTS
from .interchange_fixtures import dispatch
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_interchange_sql_statement_sources import _write

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

EXPORT_OSSIE = "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie"
EXPORT_NATIVE = "/namespaces/{namespaceId}/export-metrics?documentFormat=coa-native"
IMPORT_OSSIE = "/namespaces/{namespaceId}/import-metrics?documentFormat=ossie"
IMPORT_NATIVE = "/namespaces/{namespaceId}/import-metrics?documentFormat=coa-native"
GRAPH_A = {**AFFINITY["source"], "name": "affinity-graph"}
SQL_A = {"sourceId": "orders_db", "name": "orders-db", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}


class _Registry:
    """The sources registry per namespace: get, look up, exists and list."""

    def __init__(self, items: dict[str, list[dict[str, Any]]]) -> None:
        self.items = {ns: {i["sourceId"]: i for i in rows} for ns, rows in items.items()}

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        item = self.items.get(namespace, {}).get(data_source_id, {})
        return {**item, "status": item.get("status", "APPROVED")} if item else {}  # a verified source

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return await self.get_source(namespace, data_source_id)

    async def namespace_exists(self, namespace: str) -> bool:
        return namespace in self.items

    async def list_sources(self, namespace: str) -> list[dict[str, Any]] | None:
        return list(self.items.get(namespace, {}).values())


def _send(
    registry: _Registry,
    method: str,
    resource: str,
    namespace: str,
    body: object = None,
    query: dict[str, str] | None = None,
) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": namespace},
        "queryStringParameters": query,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with patch.object(evaluate_metrics, "_sources_registry", return_value=registry):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _load(registry: _Registry, namespace: str, source: dict[str, Any], documents: list[dict[str, Any]]) -> None:
    body = {"dataSourceId": source["sourceId"], "documents": documents, "loss": []}
    status, answer = _send(
        registry, "POST", "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents", namespace, body
    )
    assert status == 200, answer


def _datasets(namespace: str) -> dict[str, str]:
    """Dataset name -> the source id it is stored with in ``namespace``."""
    catalog = Catalog(store=NeptuneEnvelopeStore([namespace]))
    return {d.name: d.source.data_source_id for d in catalog.datasets(namespace)}


def _record_keys(namespace: str) -> set[tuple[str, str]]:
    return set(Catalog(store=NeptuneEnvelopeStore([namespace])).record_keys(namespace))


def _graph_a(extra_b: list[dict[str, Any]]) -> _Registry:
    registry = _Registry({"NA": [GRAPH_A, SQL_A], "NB": extra_b})
    _load(registry, "NA", GRAPH_A, AFFINITY["documents"])
    return registry


def _native_export(registry: _Registry, namespace: str = "NA") -> str:
    status, body = _send(registry, "GET", EXPORT_NATIVE, namespace)
    assert status == 200, body
    return body["content"]


def test_the_coa_native_export_names_each_source_it_references() -> None:
    doc = json.loads(_native_export(_graph_a([])))
    assert doc["sources"] == [
        {"dataSourceId": "affinity_graph", "name": "affinity-graph", "sourceSubType": "RDF_SPARQL"}
    ]


def test_a_coa_native_export_imports_into_another_namespace_by_source_name() -> None:
    b_graph = {**GRAPH_A, "sourceId": "b-graph-1"}
    registry = _graph_a([b_graph])
    exported = {k for k in _record_keys("NA")}
    status, body = _send(registry, "POST", IMPORT_NATIVE, "NB", {"content": _native_export(registry)})
    assert status == 200, body
    assert body["imported"] == len(AFFINITY["documents"])
    assert _record_keys("NB") == exported  # ids kept
    assert set(_datasets("NB").values()) == {"b-graph-1"}  # rewritten to B's source


def test_an_ossie_export_imports_into_another_namespace_by_source_name() -> None:
    registry = _Registry({"NA": [SQL_A], "NB": [{**SQL_A, "sourceId": "b-orders"}]})
    _load(registry, "NA", SQL_A, SQL_DOCUMENTS)
    status, body = _send(registry, "GET", EXPORT_OSSIE, "NA")
    assert status == 200, body
    status, body = _send(registry, "POST", IMPORT_OSSIE, "NB", {"content": body["content"]})
    assert status == 200, body
    assert _datasets("NB") == {"orders": "b-orders"}


def test_the_ossie_export_names_only_the_sources_its_document_references() -> None:
    registry = _Registry({"NA": [GRAPH_A, SQL_A]})
    _load(registry, "NA", GRAPH_A, AFFINITY["documents"])
    _load(registry, "NA", SQL_A, SQL_DOCUMENTS)
    status, body = _send(registry, "GET", EXPORT_OSSIE, "NA")
    assert status == 200, body
    (model,) = [e for e in ossie.load(body["content"])["custom_extensions"] if e["vendor_name"] == "COA"]
    assert json.loads(model["data"])["sources"] == [
        {"dataSourceId": "orders_db", "name": "orders-db", "sourceSubType": "GLUE_DATABASE"}
    ]
    assert "affinity" not in body["content"]  # still no graph object in Ossie


@pytest.mark.parametrize(
    "b_sources, reason",
    [
        ([], "no source of that name"),
        ([{**GRAPH_A, "sourceId": "b-1"}, {**GRAPH_A, "sourceId": "b-2"}], "two sources of that name"),
        ([{**SQL_A, "sourceId": "b-sql", "name": "affinity-graph"}], "a source of that name of another kind"),
        ([{**GRAPH_A, "sourceId": "b-1", "status": "DELETING"}], "the only source of that name is being deleted"),
        ([{**GRAPH_A, "sourceId": "b-1", "status": "DELETE_FAILED"}], "the only source of that name failed to delete"),
    ],
)
def test_an_unresolved_source_is_refused_before_any_write_naming_it(b_sources, reason) -> None:
    registry = _graph_a(b_sources)
    status, body = _send(registry, "POST", IMPORT_NATIVE, "NB", {"content": _native_export(registry)})
    assert status == 404, (reason, body)
    assert "affinity-graph" in body["message"] and "affinity_graph" in body["message"], body
    assert _record_keys("NB") == set(), reason


@pytest.mark.parametrize("status", ["DELETING", "DELETE_FAILED"])
def test_a_source_being_deleted_does_not_count_against_its_approved_namesake(status) -> None:
    registry = _graph_a([{**GRAPH_A, "sourceId": "b-gone", "status": status}, {**GRAPH_A, "sourceId": "b-ok"}])
    status_code, body = _send(registry, "POST", IMPORT_NATIVE, "NB", {"content": _native_export(registry)})
    assert status_code == 200, body
    assert set(_datasets("NB").values()) == {"b-ok"}


@pytest.mark.parametrize(
    "held, differs",
    [
        ({**GRAPH_A, "name": "something-else"}, "something-else"),
        ({**GRAPH_A, "sourceSubType": "GLUE_DATABASE"}, "GLUE_DATABASE"),
    ],
)
def test_an_id_the_target_holds_for_another_source_is_refused_before_any_write(held, differs) -> None:
    """R1354-1: B holds A's exported id, but for a source of another name or kind: never bound."""
    registry = _graph_a([held])
    status, body = _send(registry, "POST", IMPORT_NATIVE, "NB", {"content": _native_export(registry)})
    assert status == 409, body
    assert {"affinity_graph", "affinity-graph", differs} <= set(_quoted(body["message"])), body
    assert _record_keys("NB") == set()


@pytest.mark.parametrize("unnamed", [{}, {"name": ""}, {"name": None}])
def test_an_id_the_target_holds_is_refused_when_the_file_lists_it_without_a_name(unnamed) -> None:
    """A listed entry without a name is never bound by its id alone."""
    registry = _graph_a([GRAPH_A])
    doc = json.loads(_native_export(registry))
    for entry in doc["sources"]:
        entry.pop("name")
        entry.update(unnamed)
    status, body = _send(registry, "POST", IMPORT_NATIVE, "NB", {"content": json.dumps(doc)})
    assert status == 409, body
    assert "affinity_graph" in _quoted(body["message"]) and "no name" in body["message"], body
    assert _record_keys("NB") == set()


def _quoted(message: str) -> list[str]:
    return [part for i, part in enumerate(message.split("'")) if i % 2]


def test_an_id_the_target_already_holds_is_refused_before_any_write() -> None:
    b_graph = {**GRAPH_A, "sourceId": "b-graph-1"}
    registry = _graph_a([b_graph])
    (one,) = copy.deepcopy([d for d in AFFINITY["documents"] if d["kind"] == "dataset"])
    one["document"]["source"]["dataSourceId"] = b_graph["sourceId"]  # B already holds this dataset, on B's source
    _load(registry, "NB", b_graph, [one])
    before = _record_keys("NB")
    status, body = _send(registry, "POST", IMPORT_NATIVE, "NB", {"content": _native_export(registry)})
    assert status >= 400, body
    assert _record_keys("NB") == before


def test_a_same_namespace_reimport_never_overwrites() -> None:
    registry = _graph_a([])
    before = _record_keys("NA")
    status, body = _send(registry, "POST", IMPORT_NATIVE, "NA", {"content": _native_export(registry)})
    assert status >= 400, body
    assert _record_keys("NA") == before


def test_a_file_without_sources_still_imports_where_its_source_ids_are_registered() -> None:
    registry = _graph_a([{**GRAPH_A}])  # NB registers A's own id
    doc = json.loads(_native_export(registry))
    doc.pop("sources")
    status, body = _send(registry, "POST", IMPORT_NATIVE, "NB", {"content": coa_native.dump(doc)})
    assert status == 200, body
    assert set(_datasets("NB").values()) == {"affinity_graph"}


_PERMISSIVE = {gc.PERMISSIVE_ENV: "true"}  # CreateMetric's own source checks, as golden_compat's local store runs them


@patch.dict("os.environ", _PERMISSIVE)
def _with_a_fragment_metric(registry: _Registry) -> str:
    """NA's opt-in Ossie export, with a metric-store fragment metric on orders_db's sales.orders."""
    _load(registry, "NA", SQL_A, SQL_DOCUMENTS)
    metric = MetricDefinition(name="buyers", description="Customers who ordered", data_source_id="orders_db",
                              source_table="sales.orders", expression_dialects=[],
                              fragment=FragmentSpec(member_key="o.customer_id"), defined_by="demo-admin")  # fmt: skip
    _write("NA", metric, "demo-admin")
    status, body = _send(registry, "GET", EXPORT_OSSIE, "NA", query={"fragmentMetrics": "true"})
    assert status == 200, body
    return str(body["content"])


@patch.dict("os.environ", _PERMISSIVE)
def test_an_ossie_fragment_metric_imports_into_another_namespace_on_its_source_there() -> None:
    """The record's dataSourceId is mapped by source name, as the datasets' are."""
    registry = _Registry({"NA": [SQL_A], "NB": [{**SQL_A, "sourceId": "b-orders"}]})
    status, body = _send(registry, "POST", IMPORT_OSSIE, "NB", {"content": _with_a_fragment_metric(registry)})
    assert status == 200, body
    (stored,) = fragment_definitions("NB", ["buyers"])
    assert stored.data_source_id == "b-orders", stored


@patch.dict("os.environ", _PERMISSIVE)
def test_a_fragment_record_naming_a_source_the_target_lacks_is_refused_before_any_write() -> None:
    """The route's source check reads the record's dataSourceId too: an unknown one is a 404, nothing written."""
    registry = _Registry({"NA": [SQL_A], "NB": [{**SQL_A, "sourceId": "b-orders"}]})
    doc = ossie.load(_with_a_fragment_metric(registry))
    (buyers,) = [m for m in doc["metrics"] if m["name"] == "buyers"]
    (entry,) = [json.loads(e["data"]) for e in buyers["custom_extensions"] if e["vendor_name"] == "COA"]
    entry["fragmentMetric"] = json.dumps({**json.loads(entry["fragmentMetric"]), "dataSourceId": "ds-missing"})
    buyers["custom_extensions"] = [{"vendor_name": "COA", "data": json.dumps(entry)}]
    content = ossie.dump(doc)
    status, body = _send(registry, "POST", IMPORT_OSSIE, "NB", {"content": content})
    assert status == 404 and "ds-missing" in body["message"], body
    assert _record_keys("NB") == set() and fragment_definitions("NB", ["buyers"]) == []
