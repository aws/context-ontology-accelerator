# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph sources and Ossie (supersedes 's model-extension shape).

SQL definitions live in Ossie and graph definitions in the COA-native format, always as separate
documents. The Ossie document holds only relational objects: no graph dataset, field, entity, predicate
relationship, segment or metric is written anywhere in it, not even its COA extension; each is a
``graph_source`` loss. A mixed namespace gets both documents, and together they hold the whole model.
A graph-only namespace's Ossie export refuses and points to the COA-native export.
"""

from __future__ import annotations

import json

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import ModelError
from coa_metrics import coa_native, ossie

from .governed_fixtures import NS, _governed, _sources
from .governed_fixtures import _graph_only_catalog as _graph_only
from .governed_fixtures import _mixed_catalog as _mixed

pytestmark = pytest.mark.unit

GRAPH_DATASETS = {"events", "households", "shows", "viewers"}

GRAPH_NAMES = (*GRAPH_DATASETS, "household", "watched_genre", "avg_minutes", "total_minutes", "events_to_shows")


def test_the_ossie_document_holds_no_graph_object_anywhere() -> None:
    doc, _ = ossie.export_ossie(_mixed(), NS, name="tv")
    assert [d["name"] for d in doc["datasets"]] == ["orders"] and [m["name"] for m in doc["metrics"]] == ["revenue"]
    text = json.dumps(doc)
    assert "graphClass" not in text and "https://example.test/tv/" not in text
    assert [n for n in GRAPH_NAMES if f'"{n}"' in text or f'\\"{n}\\"' in text] == []


def test_each_graph_object_is_a_graph_source_loss_naming_the_coa_native_format() -> None:
    catalog = _mixed()
    _, report = ossie.export_ossie(catalog, NS, name="tv")
    graph = {(e["object"], e["path"]) for e in report["losses"] if e["reason"] == "graph_source"}
    fields = {
        (f"field:{d.name}.{f.name}", "field")
        for d in catalog.datasets(NS)
        if d.name in GRAPH_DATASETS
        for f in d.fields
    }
    expected = {(f"dataset:{n}", "dataset") for n in GRAPH_DATASETS} | {("entity:household", "entity")} | fields
    expected |= {
        ("metric:avg_minutes", "metric"),
        ("metric:total_minutes", "metric"),
        ("segment:watched_genre", "segment"),
    }
    expected |= {
        (f"relationship:{r}", "relationship")
        for r in ("events_to_households", "events_to_shows", "viewers_to_households")
    }
    assert graph == expected
    assert all("coa-native" in e["message"] for e in report["losses"] if e["reason"] == "graph_source")


def test_relational_objects_stay_native_in_a_mixed_namespace() -> None:
    doc, _ = ossie.export_ossie(_mixed(), NS, name="tv")
    orders = doc["datasets"][0]
    assert orders["source"] == "sales.orders" and orders["primary_key"] == ["order_id"]
    assert doc["metrics"][0]["expression"] == {
        "dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}]
    }


def test_a_mixed_namespace_gets_both_documents_and_together_they_round_trip_exactly() -> None:
    source = _mixed()
    doc, _ = ossie.export_ossie(source, NS, name="tv")
    native = coa_native.export_coa_native(source, NS, name="tv")
    target = _sources(Catalog())
    ossie.import_ossie(ossie.dump(doc), target, NS, principal="R")
    coa_native.import_coa_native(coa_native.dump(native), target, NS, principal="R")
    assert _governed(target) == _governed(source)
    assert ossie.dump(ossie.export_ossie(target, NS, name="tv")[0]) == ossie.dump(doc)
    assert coa_native.dump(coa_native.export_coa_native(target, NS, name="tv")) == coa_native.dump(native)


def test_a_graph_only_namespace_refuses_ossie_export_and_points_to_coa_native() -> None:
    with pytest.raises(ModelError) as raised:
        ossie.export_ossie(_graph_only(), NS, name="tv")
    assert raised.value.code == "graph_only_namespace" and coa_native.FORMAT in str(raised.value)


def test_the_graph_only_refusal_names_the_export_route_not_a_python_module() -> None:
    with pytest.raises(ModelError) as raised:
        ossie.export_ossie(_graph_only(), NS, name="tv")
    message = str(raised.value)
    assert "coa_metrics" not in message
    assert "export-metrics" in message and "documentFormat=coa-native" in message
