# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph metrics created in the console leave only through the COA-native file.

A namespace holding a SQL metric, the console-created graph segment (the shared contract body) and a graph metric
with an aggregate exports the SQL metric alone in Ossie 0.2, each graph object a `graph_source` loss, and
the graph objects alone in COA-native; both files import into an empty namespace to the same catalog.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.metrics import encode_metric
from coa_common.governed_model.segments import encode_segment
from coa_common.governed_model.sources import Source
from coa_metrics import coa_native, ossie

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[4]
BODY = json.loads((REPO / "tests" / "unit" / "fixtures" / "graph-segment-create-body.json").read_text())["body"]
S = "https://example.test/affinity/schema/"
NS = "N1"


def _sources(catalog: Catalog) -> Catalog:
    catalog.register_source(NS, Source("affinity_graph", "sparql", "1.1"))
    catalog.register_source(NS, Source("orders_db", "sql", "TRINO"))
    return catalog


def _namespace() -> Catalog:
    catalog = _sources(Catalog())
    import_namespace(catalog, NS, {"documents": BODY["documents"], "loss": []}, principal="console-user")
    catalog.create_dataset(
        NS,
        {
            "name": "views",
            "source": {"dataSourceId": "affinity_graph", "graphClass": S + "View"},
            "primaryKey": ["view"],
            "fields": [{"name": "view", "datatype": "iri"},
                       {"name": "minutes", "datatype": "decimal", "expr": {"predicate": S + "minutes"}, "scale": 1}],
        },
    )  # fmt: skip
    catalog.create_relationship(
        NS,
        {
            "name": "viewed_by",
            "from": "views",
            "to": "household_members",
            "cardinality": "MANY_TO_ONE",
            "graph": {"predicate": S + "viewed", "direction": "OBJECT_TO_SUBJECT"},
        },
    )
    catalog.create_metric(NS, {"name": "minutes_watched", "dataset": "views",
                               "measure": {"agg": "SUM", "field": "views.minutes"}}, "console-user")  # fmt: skip
    catalog.create_dataset(
        NS,
        {
            "name": "orders",
            "source": {"dataSourceId": "orders_db", "table": "sales.orders"},
            "primaryKey": ["order_id"],
            "fields": [{"name": "order_id", "datatype": "string"}, {"name": "amount", "datatype": "decimal"}],
        },
    )
    catalog.create_metric(NS, {"name": "revenue", "dataset": "orders",
                               "measure": {"agg": "SUM", "field": "orders.amount"}}, "P")  # fmt: skip
    return catalog


def _governed(catalog: Catalog) -> dict[str, list[str]]:
    return {
        "segments": sorted(json.dumps(encode_segment(s), sort_keys=True) for s in catalog.segments(NS)),
        "metrics": sorted(json.dumps(encode_metric(m), sort_keys=True) for m in catalog.metrics(NS)),
    }


def test_the_ossie_file_holds_the_sql_metric_alone() -> None:
    doc, report = ossie.export_ossie(_namespace(), NS, name=NS)
    ossie.validate(doc)
    assert [m["name"] for m in doc["metrics"]] == ["revenue"]
    text = ossie.dump(doc)
    assert "streamflixFan" not in text and "minutes_watched" not in text and S not in text
    lost = {loss["object"] for loss in report["losses"] if loss["reason"] == "graph_source"}
    assert {"segment:streamflixFan", "metric:minutes_watched"} <= lost, lost


def test_the_coa_native_file_holds_the_graph_objects_alone() -> None:
    doc = coa_native.export_coa_native(_namespace(), NS, name=NS)
    keys = {(d["kind"], d["key"]) for d in doc["documents"]}
    assert {("segment", "streamflixFan"), ("dataset", "views"), ("dataset", "household_members")} <= keys
    assert any(kind == "metric" for kind, _ in keys)
    assert ("dataset", "orders") not in keys and "revenue" not in json.dumps(doc)


def test_both_files_round_trip_into_an_empty_namespace() -> None:
    source = _namespace()
    ossie_text = ossie.dump(ossie.export_ossie(source, NS, name=NS)[0])
    native_text = coa_native.dump(coa_native.export_coa_native(source, NS, name=NS))
    target = _sources(Catalog())
    coa_native.import_coa_native(native_text, target, NS, principal="R")
    ossie.import_ossie(ossie_text, target, NS, principal="R")
    assert _governed(target) == _governed(source)
