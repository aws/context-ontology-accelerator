# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A metric name is held once per namespace, across kinds and stores.

CreateMetric and the OSI 1.0 imports write governed envelopes (a raw SQL metric's metric-store subject is its own
projection). A metric-store subject main wrote holds its name too. So each write refuses a name either holds:
CreateMetric 409, a metric-record import already_exists, and a governed-model or COA-native import duplicate_name.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from coa_metrics import metric_grant, neptune_client
from coa_metrics.api.import_job_store import MetricDisposition
from coa_metrics.api.import_worker import _apply_offset_plan, _build_offset_plan, _release_created
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricNeptuneClient
from coa_metrics.osi_parser import parse_osi_yaml

from . import golden_compat as gc
from . import h2_recorder as h2

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

GOVERNED_IMPORT = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
IMPORT_RECORDS = "/namespaces/{namespaceId}/import-metrics?documentFormat=metric-records"
EXPORT_RECORDS = "/namespaces/{namespaceId}/export-metrics?documentFormat=metric-records"
EXPORT_OSSIE = "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie"
OSI_SAMPLE = Path(__file__).resolve().parents[2] / "examples" / "sample-osi-import.yaml"
_UNRESTRICTED = metric_grant.MetricGrant(surface="ImportOsi", namespace=gc.NAMESPACE, allowed=None, strict=True)


def _stored() -> tuple[str, list[str]]:
    return repr(NeptuneEnvelopeStore([gc.NAMESPACE]).snapshot()), sorted(h2._legacy_names())


def _create_body(name: str) -> dict[str, Any]:
    """total_revenue's own CreateMetric body (as GetMetric answers it), under ``name``."""
    got = h2._send("GET", h2.METRIC, name="total_revenue")["body"]["metric"]
    keys = ("description", "dataSourceId", "sourceTable", "expression")
    return {"name": name, **{k: got[k] for k in keys if k in got}}


def test_create_metric_refuses_a_governed_metric_s_name() -> None:
    with h2.built("sql-metrics-mixed"):
        before = _stored()
        answer = h2._send("POST", h2.METRICS, _create_body("revenue"))
        after = _stored()
    assert answer["status"] == 409, answer
    assert answer["body"]["message"] == f"Metric 'revenue' already exists in namespace '{gc.NAMESPACE}'", answer
    assert after == before


def test_a_record_import_refuses_a_governed_metric_s_name() -> None:
    with h2.built("sql-metrics-mixed"):
        content = json.loads(h2._send("GET", EXPORT_RECORDS, query={"name": "total_revenue"})["body"]["content"])
        content["metrics"][0]["name"] = "revenue"
        before = _stored()
        answer = h2._send("POST", IMPORT_RECORDS, {"content": json.dumps(content)})
        after = _stored()
    assert answer["status"] == 400, answer
    assert [r["code"] for r in answer["body"]["refusals"]] == ["already_exists"], answer
    assert after == before


def _governed_metric(name: str) -> dict[str, Any]:
    document = {"name": name, "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}
    return {"kind": "metric", "key": "01J00000000000000000000M42", "document": document}


@pytest.mark.parametrize("route", ["governed", "coa-native"])
def test_a_governed_import_refuses_a_metric_store_metric_s_name(route: str) -> None:
    documents = [_governed_metric("total_revenue")]
    with h2.built("sql-metrics-mixed"):
        before = _stored()
        if route == "governed":
            answer = h2._send(
                "POST", GOVERNED_IMPORT, {"dataSourceId": gc.SQL_SOURCE["sourceId"], "documents": documents}
            )
        else:
            content = {"format": "coa-native-governed-model", "schema": "urn:coa:schema:governed-model:1",
                       "formatVersion": 1, "name": gc.NAMESPACE, "documents": documents, "loss": []}  # fmt: skip
            answer = h2._send("POST", gc.ROUTES["coa-native"], {"content": json.dumps(content)})
        after = _stored()
    assert (answer["status"], answer["body"]) == (
        400,
        {"code": "duplicate_name", "message": "metric 'total_revenue' already exists"},
    ), answer
    assert after == before


def _osi_file_naming(name: str) -> str:
    """The OSI 1.0 sample file with its first metric renamed ``name``."""
    doc = yaml.safe_load(OSI_SAMPLE.read_text())
    doc["metrics"] = [{**doc["metrics"][0], "name": name}]
    return yaml.safe_dump(doc, sort_keys=False)


def test_an_osi_import_skips_a_governed_metric_s_name_and_names_it() -> None:
    """The OSI 1.0 import skips such a metric, as it skips a name it may not overwrite, and writes the rest."""
    with h2.built("sql-metrics-mixed"):
        answer = h2._send("POST", gc.ROUTES["osi"], {"content": _osi_file_naming("order_count")})
        stored = MetricNeptuneClient().get_metric(gc.NAMESPACE, "order_count")
    assert answer["status"] == 200, answer
    assert stored is None, stored
    assert "Metric 'order_count': skipped — a governed metric named 'order_count' exists in namespace " in " ".join(
        answer["body"].get("warnings", [])
    ), answer["body"]


def test_a_queued_osi_import_plans_a_governed_metric_s_name_as_that_error() -> None:
    with h2.built("sql-metrics-mixed"):
        document = parse_osi_yaml(_osi_file_naming("order_count")).document
        assert document is not None
        plan = _build_offset_plan(gc.NAMESPACE, 0, document.metrics, document, MetricNeptuneClient(), _UNRESTRICTED)
    (entry,) = plan.entries
    assert entry.disposition == MetricDisposition.ERROR
    assert entry.error is not None and "a governed metric named 'order_count' exists in namespace" in entry.error


def test_an_osi_import_skips_a_governed_name_a_metric_store_copy_already_holds() -> None:
    """A shadow an earlier build stored: the import skips the name rather than overwrite the copy (no store guard)."""
    with h2.built("sql-metrics-mixed"):
        _seed_shadow("revenue", "the earlier build's revenue")
        answer = h2._send("POST", gc.ROUTES["osi"], {"content": _osi_file_naming("revenue")})
        stored = MetricNeptuneClient().get_metric(gc.NAMESPACE, "revenue")
    assert answer["status"] == 200, answer
    assert stored is not None and stored.description == "the earlier build's revenue", stored
    assert "a governed metric named 'revenue' exists in namespace" in " ".join(answer["body"].get("warnings", []))


def _seed_shadow(name: str, description: str) -> None:
    client = MetricNeptuneClient()
    copied = client.get_metric(gc.NAMESPACE, "total_revenue")
    assert copied is not None
    metric = copied.__class__(**{**copied.__dict__, "name": name, "description": description})
    triples = "\n".join(client._build_triples(gc.NAMESPACE, metric))
    graph = neptune_client._iri(neptune_client._named_graph(gc.NAMESPACE))
    neptune_client._sparql_update(f"INSERT DATA {{ GRAPH {graph} {{\n{triples}\n}} }}")


def test_a_queued_create_never_overwrites_a_metric_created_between_plan_and_apply() -> None:
    """The plan said CREATE; another writer created the name before the apply: theirs is kept, named, not counted."""
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        document = parse_osi_yaml(_osi_file_naming("brand_new")).document
        assert document is not None
        plan = _build_offset_plan(gc.NAMESPACE, 0, document.metrics, document, MetricNeptuneClient(), _UNRESTRICTED)
        assert plan.entries[0].disposition == MetricDisposition.CREATE
        other = {**_create_body("brand_new"), "description": "the other writer's"}
        assert h2._send("POST", h2.METRICS, other)["status"] == 201
        created, _, errors, _ = _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
        stored = MetricNeptuneClient().get_metric(gc.NAMESPACE, "brand_new")
    assert created == 0
    assert errors == [
        "brand_new: a metric named 'brand_new' was created or changed by another writer since this import planned "
        "it; it was not imported"
    ]
    assert stored is not None and stored.description == "the other writer's"


def test_a_replayed_chunk_counts_its_own_create_once_and_writes_nothing_again() -> None:
    """A chunk is applied again until it is accounted: the metric its first apply created is its own."""
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        document = parse_osi_yaml(_osi_file_naming("brand_new")).document
        assert document is not None
        plan = _build_offset_plan(gc.NAMESPACE, 0, document.metrics, document, MetricNeptuneClient(), _UNRESTRICTED)
        first = _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
        stored = MetricNeptuneClient().get_metric(gc.NAMESPACE, "brand_new")
        again = _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
        after = MetricNeptuneClient().get_metric(gc.NAMESPACE, "brand_new")
    assert first[0] == again[0] == 1 and first[2] == again[2] == [], (first, again)
    assert stored == after


def test_a_create_racing_a_governed_import_of_its_name_is_refused_by_the_store() -> None:
    """The governed import of zz lands after CreateMetric read the governed names: the store's insert itself
    refuses, so zz is not held by both."""
    with h2.built("sql-metrics-mixed"):
        governed = h2._send("POST", GOVERNED_IMPORT, {"dataSourceId": gc.SQL_SOURCE["sourceId"],
                                                      "documents": [_governed_metric("zz")]})  # fmt: skip
        created = h2._send("POST", h2.METRICS, _create_body("zz"))
        legacy = MetricNeptuneClient().get_metric(gc.NAMESPACE, "zz")
    assert governed["status"] == 200, governed
    assert created["status"] == 409, created
    assert legacy is None


def test_a_governed_import_racing_a_create_of_its_name_is_refused_by_the_store() -> None:
    """CreateMetric of yy lands after the governed import checked the metric store: the governed write itself
    refuses, so yy is not held by both."""
    document = {**_governed_metric("yy"), "key": "01J00000000000000000000M43"}
    with h2.built("sql-metrics-mixed"):
        assert h2._send("POST", h2.METRICS, _create_body("yy"))["status"] == 201
        answer = h2._send("POST", GOVERNED_IMPORT, {"dataSourceId": gc.SQL_SOURCE["sourceId"],
                                                    "documents": [document]})  # fmt: skip
        store = NeptuneEnvelopeStore([gc.NAMESPACE])
        held = [store.get((gc.NAMESPACE, "metric", k)).document for k in store.keys(gc.NAMESPACE, "metric")]
    assert answer["status"] >= 400, answer
    assert [list(d["measure"]) for d in held if d["name"] == "yy"] == [["sqlStatement"]]  # CreateMetric's, alone


def test_a_replayed_chunk_names_its_own_create_that_another_writer_changed_and_keeps_their_change() -> None:
    """UpdateMetric rewrites the metric, dropping this import's write token, so the replay can't know it as its own:
    it says the metric changed since this import planned it, and leaves the other writer's edit."""
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        document = parse_osi_yaml(_osi_file_naming("brand_new")).document
        assert document is not None
        plan = _build_offset_plan(gc.NAMESPACE, 0, document.metrics, document, MetricNeptuneClient(), _UNRESTRICTED)
        _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
        edited = {**_create_body("brand_new"), "description": "edited meanwhile"}
        assert h2._send("PUT", h2.METRIC, edited, name="brand_new")["status"] == 200
        created, _, errors, _ = _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
        stored = MetricNeptuneClient().get_metric(gc.NAMESPACE, "brand_new")
    assert created == 0
    assert errors == [
        "brand_new: a metric named 'brand_new' was created or changed by another writer since this import planned "
        "it; it was not imported"
    ]
    assert stored is not None and stored.description == "edited meanwhile"


def test_a_chunk_not_yet_accounted_keeps_its_write_tokens_for_the_replay() -> None:
    """Tokens are dropped only once the chunk is accounted: before that, the replay must still know its own create."""
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        document = parse_osi_yaml(_osi_file_naming("brand_new")).document
        assert document is not None
        plan = _build_offset_plan(gc.NAMESPACE, 0, document.metrics, document, MetricNeptuneClient(), _UNRESTRICTED)
        _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
        _release_created(gc.NAMESPACE, plan, "job-1", MetricNeptuneClient(), accounted=False)
        again = _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
    assert again[0] == 1 and again[2] == [], again


_FRAGMENT_BODY = {
    "name": "affinity_to",
    "description": "Members with an affinity to a topic",
    "dataSourceId": "ds-1",
    "sourceTable": "members",
    "fragment": {
        "memberKey": "m.id",
        "filters": [{"column": "m.topic_id", "op": "EQ", "param": "topic"}],
        "parameters": [{"name": "topic", "type": "ENTITY"}],
    },
}


@pytest.mark.parametrize("route", ["import", "validate"])
def test_a_governed_import_refuses_a_name_a_fragment_on_another_source_holds(route: str) -> None:
    """The fragment's source (ds-1) is not the import's, so the importing catalog can't read it; its name holds."""
    with h2.built("sql-metrics-mixed"):
        assert h2._send("POST", h2.METRICS, _FRAGMENT_BODY)["status"] == 201
        before = _stored()
        answer = h2._send(
            "POST",
            "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
            + ("&dryRun=true" if route == "validate" else ""),
            {"dataSourceId": gc.SQL_SOURCE["sourceId"], "documents": [_governed_metric("affinity_to")]},
        )
        after = _stored()
    if route == "import":
        assert (answer["status"], answer["body"]["code"]) == (400, "duplicate_name"), answer
    else:
        assert (answer["status"], answer["body"]["valid"], answer["body"]["code"]) == (200, False, "duplicate_name")
    assert after == before
