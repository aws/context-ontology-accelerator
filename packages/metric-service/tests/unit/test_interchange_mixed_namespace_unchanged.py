# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A mixed namespace leaves and comes back through Ossie 0.2 and COA-native as the previous release wrote it.

The namespace holds governed SQL (the orders dataset, revenue and order_count), a raw SQL metric only the metric
store holds (housemate_total), a fragment metric (paid_with, from the OSI 1.0 fragments file) and the graph demo
with its T1A graph metrics. Each export (Ossie with and without ``fragmentMetrics=true``, and COA-native) is
compared with a golden recorded on the previous release: the file byte for byte and the route's report, with
generated ids and today's date normalised. Each file imported into an empty namespace leaves the same objects there
as it did on that release: what the import answered, ListMetrics and GetMetric of every metric, the governed
catalog's encoded documents, and every raw SQL and fragment metric's metric record wherever it is stored. A part this
change is known to write differently is marked with the reason (``_diverges``).

A graph-only namespace has no Ossie file: the export refuses it with the same typed reason. In the mixed namespace
SPARQL is never presented as Ossie: every graph object is a ``graph_source`` loss of the Ossie export and travels
only in the COA-native file.

``COA_RECORD_INTERCHANGE_GOLDENS=1`` rewrites the goldens instead of comparing. The goldens in
``fixtures/interchange_mixed_namespace`` were recorded on the previous release's interchange commit (374aa770f).
The two Ossie import counts include the corrected count of the root COA SQL metric ``housemate_total``;
all other golden values remain from that release.
"""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import export_namespace
from coa_metrics import governed_store
from coa_metrics.api import metric_records
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricNeptuneClient

from . import golden_compat as gc
from . import h2_recorder as h2

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

GOLDENS = Path(__file__).resolve().parent / "fixtures" / "interchange_mixed_namespace"
RECORD = os.environ.get("COA_RECORD_INTERCHANGE_GOLDENS") == "1"
EXPORTS = {  # golden name: (export route, query)
    "ossie": ("/namespaces/{namespaceId}/export-metrics?documentFormat=ossie", None),
    "ossie-fragments": ("/namespaces/{namespaceId}/export-metrics?documentFormat=ossie", {"fragmentMetrics": "true"}),
    "coa-native": ("/namespaces/{namespaceId}/export-metrics?documentFormat=coa-native", None),
}
IMPORT_ROUTE = {name: gc.ROUTES["coa-native" if name == "coa-native" else "ossie"] for name in EXPORTS}
GRAPH_SOURCE_ID = gc.GRAPH_SOURCE["sourceId"]


def _fragment_metric_only() -> str:
    """The OSI 1.0 fragments file with its fragment metric alone (its order_count is governed here)."""
    doc = yaml.safe_load((gc.INPUTS / "osi-1.0-fragments.yaml").read_text())
    doc["metrics"] = [m for m in doc["metrics"] if m["name"] == "paid_with"]
    return yaml.safe_dump(doc, sort_keys=False)


def _mixed() -> None:
    gc._sql_metrics()
    MetricNeptuneClient().create_metric(gc.NAMESPACE, h2.HOUSEMATE_TOTAL)
    answer = h2._send("POST", gc.ROUTES["osi"], {"content": _fragment_metric_only()})
    assert answer["status"] == 200, answer
    gc._t1a_seed()


WORLDS = {"mixed": _mixed, "graph-only": gc._t1a_seed}


def _in(world: str, run: Any) -> Any:
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        if world:
            WORLDS[world]()
        return run()


def _export(name: str) -> dict[str, Any]:
    route, query = EXPORTS[name]
    return h2._send("GET", route, query=query)


def _metric_records() -> dict[str, dict[str, Any]]:
    """Every raw SQL and fragment metric as its metric record, wherever it is held.

    The previous release held a fragment metric as a metric-store subject; a governed fragment metric is read as
    CreateMetric's definition. A fragment metric's compiled SQL (``expression``) is the store's, not the record's.
    """
    held = {m.name: m for m in MetricNeptuneClient().get_metrics_bulk(gc.NAMESPACE)}
    fragments = getattr(governed_store, "fragment_definitions", None)
    for metric in fragments(gc.NAMESPACE) if fragments is not None else []:
        held.setdefault(metric.name, metric)
    return {
        name: {k: v for k, v in metric_records.record_of(m).items() if k != "expression" or m.fragment is None}
        for name, m in sorted(held.items())
    }


def _stored() -> dict[str, Any]:
    """The namespace as the routes read it, the governed catalog's encoded documents, and every metric's record.

    The routes are read as the previous release answered: ``view=metrics``. A fragment metric is compared as its
    record alone: where it is stored, and so which read serves it, is the governed model's.
    """
    records = _metric_records()
    fragments = {name for name, record in records.items() if "fragment" in record}
    legacy = {"view": "metrics"}
    listed = h2._send("GET", h2.METRICS, query=legacy)
    shown = [m for m in (listed["body"] or {}).get("metrics", []) if m["name"] not in fragments]
    listed = {**listed, "body": {**(listed["body"] or {}), "metrics": shown}}
    got = {m["name"]: h2._send("GET", h2.METRIC, name=m["name"], query=legacy) for m in shown}
    catalog = Catalog(store=NeptuneEnvelopeStore([gc.NAMESPACE]), require_segment_semantics=False)
    exported = export_namespace(catalog, gc.NAMESPACE)
    kept = [d for d in exported["documents"] if d["kind"] != "metric" or "fragment" not in d["document"]["measure"]]
    documents = sorted(kept, key=lambda d: (d["kind"], str(d["document"].get("name", ""))))
    governed = {"documents": documents, "loss": exported["loss"]}
    return {"listMetrics": listed, "getMetric": got, "governed": governed, "metricRecords": records}


@functools.cache
def _round_trip(name: str) -> dict[str, Any]:
    """The export of the mixed namespace, and what importing it into an empty namespace left there, normalised."""
    exported = _in("mixed", lambda: _export(name))
    assert exported["status"] == 200, exported

    def imported() -> dict[str, Any]:
        answer = h2._send("POST", IMPORT_ROUTE[name], {"content": exported["body"]["content"]})
        return {"answer": answer, **_stored()}

    record = gc.normalised({"export": exported, "import": _in("", imported)})
    if RECORD:
        GOLDENS.mkdir(exist_ok=True)
        (GOLDENS / f"{name}.json").write_text(json.dumps(record, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
    return record


def _golden(name: str) -> dict[str, Any]:
    golden: dict[str, Any] = json.loads((GOLDENS / f"{name}.json").read_text())
    return golden


def _diverges(name: str, reason: str) -> Any:
    """A part this change is known to write differently from the previous release: see the reason."""
    return pytest.param(name, marks=pytest.mark.xfail(reason=reason, strict=False))


_FRAGMENT_RECORD = (
    "the fragmentMetric record no longer carries the metric store's compiled SQL (expression), and the COA entry's "
    "sources list the fragment metric's source (ds-1); synthesized datasets now declare the counted member column"
)
_FRAGMENT_LOSS = (
    "COA-native names the governed fragment metric an sql_object loss ('exported in Ossie') where the previous "
    "release named it a fragment_metric loss (metric-record file and OSI 1.0)"
)


@pytest.mark.parametrize("name", ["coa-native", "ossie", _diverges("ossie-fragments", _FRAGMENT_RECORD)])
def test_the_exported_file_is_the_previous_releases_byte_for_byte(name: str) -> None:
    got = _round_trip(name)["export"]["body"]["content"]
    assert got == _golden(name)["export"]["body"]["content"], name


@pytest.mark.parametrize("name", ["ossie", "ossie-fragments", _diverges("coa-native", _FRAGMENT_LOSS)])
def test_the_export_reports_the_previous_releases_losses(name: str) -> None:
    got = {k: v for k, v in _round_trip(name)["export"]["body"].items() if k != "content"}
    want = {k: v for k, v in _golden(name)["export"]["body"].items() if k != "content"}
    assert (_round_trip(name)["export"]["status"], got) == (_golden(name)["export"]["status"], want), name


@pytest.mark.parametrize("name", sorted(EXPORTS))
@pytest.mark.parametrize("part", ["answer", "listMetrics", "getMetric", "governed", "metricRecords"])
def test_the_import_leaves_the_previous_releases_objects(name: str, part: str) -> None:
    assert _round_trip(name)["import"][part] == _golden(name)["import"][part], (name, part)


def test_a_graph_only_namespace_has_no_ossie_file() -> None:
    answer = gc.normalised(_in("graph-only", lambda: _export("ossie")))
    assert answer["status"] == 400, answer
    path = GOLDENS / "graph-only-ossie.json"
    if RECORD:
        GOLDENS.mkdir(exist_ok=True)
        path.write_text(json.dumps(answer, indent=1, sort_keys=True) + "\n")
        return
    assert answer == json.loads(path.read_text())


def _carried(native: dict[str, Any]) -> set[str]:
    """Every object the COA-native file holds, as ``kind:name``."""
    return {f"{d['kind']}:{d['document'].get('name')}" for d in json.loads(native["body"]["content"])["documents"]}


def _owner(lost: str) -> str:
    """The object a loss names, a field's being its dataset's."""
    kind, _, name = lost.partition(":")
    return f"dataset:{name.split('.')[0]}" if kind == "field" else lost


def test_sparql_is_never_presented_as_ossie() -> None:
    """The relational part is the Ossie file; every graph object is a graph_source loss and travels in COA-native."""

    def both() -> tuple[dict[str, Any], dict[str, Any]]:
        return _export("ossie"), _export("coa-native")

    ossie_answer, native = _in("mixed", both)
    assert ossie_answer["status"] == 200 and native["status"] == 200, (ossie_answer, native)
    content = ossie_answer["body"]["content"]
    assert GRAPH_SOURCE_ID not in content and "sparql" not in content.lower(), "a graph source is in the Ossie file"
    graph_lost = {loss["object"] for loss in ossie_answer["body"]["losses"] if loss["reason"] == "graph_source"}
    carried = _carried(native)
    assert graph_lost and {_owner(lost) for lost in graph_lost} <= carried, (graph_lost, carried)
    assert {"segment:appAffinity", "dataset:housemates"} <= graph_lost, graph_lost
    native_text = native["body"]["content"]
    assert "revenue" not in native_text and "housemate_total" not in native_text and "paid_with" not in native_text
