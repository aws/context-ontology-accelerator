# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""COA-native round trip of a mixed namespace, against a golden recorded before the data model change.

The namespace holds governed SQL objects (golden_compat's orders dataset, revenue and order_count), a raw SQL metric
of the metric store (orders_placed), the affinity graph demo with the T1A seed (datasets, relationships, the entity,
its five segments, twelve AVG/MIN/MAX graph metrics) and a graph COUNT_DISTINCT metric filtered by the appAffinity
segment. The native ExportMetrics selector writes the graph objects; every SQL object is a loss. Its raw documents
are then imported into an empty store through the governed-documents ImportMetrics selector, preserving the
recorded source binding. The stored governed documents are read back and exported again.

The export file and its losses must byte-equal the golden's; the import's answer and stored documents (ids and
today's dates normalised) must equal the golden's; the second export must byte-equal the first.

Without the golden file the run records it from the tree it runs on (that run compares the tree with itself); it
was recorded before the converged data model.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.neptune_client import MetricNeptuneClient

from . import golden_compat as gc
from . import h2_recorder as h2

pytestmark = [pytest.mark.unit]

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "coa_native_round_trip" / "mixed-namespace.json"
EXPORT = "/namespaces/{namespaceId}/export-metrics?documentFormat=coa-native"
IMPORT = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
GRAPH_METRIC = {
    "kind": "metric",
    "key": "01JWDYOUTUBEDMACOUNT000000",
    "document": {
        "name": "youtube_fans_dma_count",
        "description": "Markets with a household that loves YouTube",
        "dataset": "households",
        "measure": {"agg": "COUNT_DISTINCT", "field": "households.dma"},
        "filters": [
            {
                "segment": "appAffinity",
                "values": {"app": "https://example.test/affinity/id/app/youtube", "minScore": "0.8"},
            }
        ],
    },
}


def _mixed_namespace() -> None:
    gc._sql_metrics()
    MetricNeptuneClient().create_metric(gc.NAMESPACE, dataclasses.replace(gc._plain_metric(), name="orders_placed"))
    gc._load(gc.GRAPH_SOURCE, [GRAPH_METRIC])


def _export() -> dict[str, Any]:
    answer = h2._send("GET", EXPORT)
    assert answer["status"] == 200, answer
    return answer["body"]


def _round_trip() -> dict[str, Any]:
    with h2.built("graph-aggregates"):
        _mixed_namespace()
        exported = _export()
    file = json.loads(exported["content"])
    datasets = {d["document"]["source"]["dataSourceId"] for d in file["documents"] if d["kind"] == "dataset"}
    assert datasets == {gc.GRAPH_SOURCE["sourceId"]}, datasets
    body = {"dataSourceId": gc.GRAPH_SOURCE["sourceId"], "documents": file["documents"], "loss": file["loss"]}
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        imported = h2._send("POST", IMPORT, body)
        stored = gc._stored()
        again = _export()
    # golden_compat also reads fragment metrics from the envelopes (the recorded run had no such key); none here.
    assert stored.pop("fragment_metrics", []) == []
    return {
        "export": exported,
        "import": gc.normalised({"answer": imported, "stored": stored}),
        "again": again,
    }


_OBSERVED: dict[str, Any] = {}


@pytest.fixture
def observed() -> dict[str, Any]:
    """The round trip, run once (under the first test's function fixtures)."""
    if not _OBSERVED:
        _OBSERVED.update(_round_trip())
        if not GOLDEN.exists():
            GOLDEN.parent.mkdir(exist_ok=True)
            GOLDEN.write_text(json.dumps(_OBSERVED, indent=1, sort_keys=True) + "\n")
    return _OBSERVED


def _golden() -> dict[str, Any]:
    return json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}


def test_the_export_file_byte_equals_the_golden(observed: dict[str, Any]) -> None:
    assert observed["export"]["content"] == _golden()["export"]["content"]


def test_the_export_losses_equal_the_golden(observed: dict[str, Any]) -> None:
    report = {k: v for k, v in observed["export"].items() if k != "content"}
    assert report == {k: v for k, v in _golden()["export"].items() if k != "content"}
    reasons = {loss["object"]: loss["reason"] for loss in report["losses"]}
    assert reasons == {
        "dataset:orders": "sql_object",
        "metric:order_count": "sql_object",
        "metric:revenue": "sql_object",
        "metric:orders_placed": "legacy_metric",
    }


def test_the_file_holds_every_graph_object_and_no_sql_object(observed: dict[str, Any]) -> None:
    file = json.loads(observed["export"]["content"])
    keys = {(d["kind"], d["key"]) for d in file["documents"]}
    assert (GRAPH_METRIC["kind"], GRAPH_METRIC["key"]) in keys
    assert {("segment", s) for s in ("appAffinity", "brandAffinity", "genreAffinity", "networkAffinity")} <= keys
    assert sum(kind == "metric" for kind, _ in keys) == 13
    assert not {"orders", "revenue", "order_count", "orders_placed"} & {key for _, key in keys}
    assert file["loss"] == []


def test_the_import_stores_the_golden_documents(observed: dict[str, Any]) -> None:
    assert observed["import"] == _golden()["import"]


def test_the_imported_documents_are_the_files_and_export_the_same_bytes(observed: dict[str, Any]) -> None:
    file = json.loads(observed["export"]["content"])
    answer, stored = observed["import"]["answer"], observed["import"]["stored"]
    assert answer == {"status": 200, "body": {"imported": len(file["documents"]), "refused": []}}
    assert stored["governed"]["documents"] == gc.normalised({"d": sorted(
        file["documents"], key=lambda d: (d["kind"], str(d["document"].get("name", "")))
    )})["d"]  # fmt: skip
    assert stored["legacy_metrics"] == []
    assert observed["again"] == {**observed["export"], "losses": []}
