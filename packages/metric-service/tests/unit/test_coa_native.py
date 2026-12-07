# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The COA-native export: graph definitions, losslessly, and clearly not Ossie.

It carries exactly a namespace's graph objects, for any namespace (graph-only or mixed), with its own
format marker, a COA schema id and no Ossie ``version``. Its import round-trips them exactly and refuses
anything that is not this format. (That a graph-only namespace's Ossie export refuses and names this format
is pinned in test_ossie_graph_fields.py.)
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


def test_the_document_is_labelled_coa_native_and_is_not_ossie() -> None:
    doc = coa_native.export_coa_native(_graph_only(), NS, name="tv")
    assert (doc["format"], doc["schema"], doc["formatVersion"]) == (coa_native.FORMAT, coa_native.SCHEMA_ID, 1)
    assert "version" not in doc and "datasets" not in doc
    with pytest.raises(ModelError):
        ossie.validate(doc)


def test_a_graph_only_namespace_round_trips_exactly() -> None:
    source = _graph_only()
    text = coa_native.dump(coa_native.export_coa_native(source, NS, name="tv"))
    target = _sources(Catalog())
    report = coa_native.import_coa_native(text, target, NS, principal="R")
    assert _governed(target) == _governed(source) and report["loss"] == []
    assert coa_native.dump(coa_native.export_coa_native(target, NS, name="tv")) == text


def test_a_mixed_namespace_s_coa_native_document_holds_exactly_its_graph_objects() -> None:
    mixed, graph = (
        coa_native.export_coa_native(_mixed(), NS, name="tv"),
        coa_native.export_coa_native(_graph_only(), NS, name="tv"),
    )
    assert sorted((d["kind"], d["key"]) for d in mixed["documents"]) == sorted(
        (d["kind"], d["key"]) for d in graph["documents"]
    )
    assert "sales.orders" not in json.dumps(mixed) and '"revenue"' not in json.dumps(mixed)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda d: d.update(format="ossie"), "unsupported_version"),
        (lambda d: d.update(schema="urn:other:1"), "unsupported_version"),
        (lambda d: d.update(formatVersion=2), "unsupported_version"),
        (lambda d: d.update(version="0.2.0.dev0"), "undeclared_field"),
        (lambda d: d.update(bogus=1), "undeclared_field"),
    ],
    ids=["format", "schema", "formatVersion", "an-ossie-version", "unknown-key"],
)
def test_anything_but_this_format_is_refused_and_nothing_is_stored(change: object, code: str) -> None:
    doc = coa_native.export_coa_native(_graph_only(), NS, name="tv")
    change(doc)  # type: ignore[operator]
    target = _sources(Catalog())
    with pytest.raises(ModelError) as raised:
        coa_native.import_coa_native(json.dumps(doc), target, NS, principal="R")
    assert raised.value.code == code
    assert target.record_keys(NS) == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda d: d.update(formatVersion=99),
            "This COA-native file cannot be imported: its formatVersion is 99; this service supports formatVersion 1.",
        ),
        (
            lambda d: d.pop("formatVersion"),
            "This COA-native file cannot be imported: its formatVersion is missing; this service supports "
            "formatVersion 1.",
        ),
        (
            lambda d: d.update(format="ossie", schema="urn:other:1"),
            'This COA-native file cannot be imported: its format is "ossie" and its schema is "urn:other:1"; '
            'this service supports format "coa-native-governed-model" and schema "urn:coa:schema:governed-model:1".',
        ),
    ],
    ids=["newer-version", "no-version", "other-format"],
)
def test_an_unsupported_file_is_refused_in_a_plain_sentence(change: object, message: str) -> None:
    doc = coa_native.export_coa_native(_graph_only(), NS, name="tv")
    change(doc)  # type: ignore[operator]
    with pytest.raises(ModelError) as raised:
        coa_native.import_coa_native(json.dumps(doc), _sources(Catalog()), NS, principal="R")
    assert (raised.value.code, raised.value.message) == ("unsupported_version", message)


def test_an_ossie_document_is_refused_by_the_coa_native_import() -> None:
    ossie_doc = ossie.dump(ossie.export_ossie(_mixed(), NS, name="tv")[0])
    with pytest.raises(ModelError) as raised:
        coa_native.import_coa_native(ossie_doc, _sources(Catalog()), NS, principal="R")
    assert raised.value.code in ("unsupported_version", "undeclared_field")


def _corrupt(catalog: Catalog, kind: str, key: str, document: dict[str, object]) -> None:
    """A stored record whose envelope reads but whose document the codec refuses: listed corrupt."""
    catalog.load_raw(NS, kind, key, json.dumps({"formatVersion": 1, "kind": kind, "revision": 1, "document": document}))


def test_every_unreadable_record_is_reported_in_one_export_or_both() -> None:
    """Nothing unreadable is lost silently.

    A graph-relevant record blocks the COA-native import (its loss list), and Ossie points to it.
    A relational one is an Ossie loss. One that cannot be classified is an Ossie loss and a non-blocking
    COA-native ``unclassified`` entry.
    """
    catalog = _mixed()
    _corrupt(catalog, "metric", "01CORRUPTRELATIONAL0000000A", {"name": "bad", "dataset": "orders", "measure": {}})
    _corrupt(catalog, "metric", "01CORRUPTGIBBERISH000000000B", {"name": 7})
    catalog.load_raw(NS, "segment", "01CORRUPTUNPARSEABLE000000D", "{not json")
    doc = coa_native.export_coa_native(catalog, NS, name="tv")
    assert doc["loss"] == []
    assert sorted(e["key"] for e in doc["unclassified"]) == [
        "01CORRUPTGIBBERISH000000000B",
        "01CORRUPTUNPARSEABLE000000D",
    ]
    target = _sources(Catalog())
    coa_native.import_coa_native(coa_native.dump(doc), target, NS, principal="R")
    assert _governed(target) == _governed(_graph_only())
    _, report = ossie.export_ossie(catalog, NS, name="tv")
    unreadable = sorted(e["object"] for e in report["losses"] if e["reason"] == "corrupt_record")
    assert unreadable == [
        "metric:01CORRUPTGIBBERISH000000000B",
        "metric:01CORRUPTRELATIONAL0000000A",
        "segment:01CORRUPTUNPARSEABLE000000D",
    ]
    graph_bad = {
        "name": "bad",
        "scope": {"dataset": "households"},
        "body": {"sparql": "?member ?p ?o"},
        "parameters": 3,
    }
    _corrupt(catalog, "segment", "01CORRUPTGRAPH00000000000C", graph_bad)
    keys = [(e["kind"], e["key"]) for e in coa_native.export_coa_native(catalog, NS, name="tv")["loss"]]
    assert keys == [("segment", "01CORRUPTGRAPH00000000000C")]
    _, report = ossie.export_ossie(catalog, NS, name="tv")
    pointer = [e for e in report["losses"] if e["object"] == "segment:01CORRUPTGRAPH00000000000C"]
    assert [(e["reason"], coa_native.FORMAT in e["message"]) for e in pointer] == [("corrupt_record", True)]


def test_a_metric_on_an_unreadable_graph_dataset_is_a_graph_record() -> None:
    """An unreadable graph dataset still makes what it holds graph-side, in both exports."""
    catalog = _mixed()
    _corrupt(
        catalog, "dataset", "ratings", {"name": "ratings", "source": {"graphClass": "https://x.test/R"}, "fields": 3}
    )
    _corrupt(catalog, "metric", "01CORRUPTONGRAPHDATASET0000E", {"name": "bad", "dataset": "ratings", "measure": {}})
    keys = sorted((e["kind"], e["key"]) for e in coa_native.export_coa_native(catalog, NS, name="tv")["loss"])
    assert keys == [("dataset", "ratings"), ("metric", "01CORRUPTONGRAPHDATASET0000E")]
    _, report = ossie.export_ossie(catalog, NS, name="tv")
    reported = {e["object"]: e["message"] for e in report["losses"] if e["reason"] == "corrupt_record"}
    assert all(coa_native.FORMAT in reported[k] for k in ("dataset:ratings", "metric:01CORRUPTONGRAPHDATASET0000E"))


def test_other_vendors_items_on_graph_objects_round_trip() -> None:
    """An ACME item on a graph dataset or field is carried, never dropped."""
    catalog = _mixed()
    acme = [{"vendor_name": "ACME", "data": '{"tier": 1}'}]
    catalog.carry(NS, "dataset:households", acme)
    catalog.carry(NS, "field:households.dma", acme)
    catalog.carry(NS, "dataset:orders", acme)  # relational: Ossie's to re-emit, not this document's
    doc = coa_native.export_coa_native(catalog, NS, name="tv")
    assert doc["carried"] == [
        {"path": "dataset:households", "items": acme},
        {"path": "field:households.dma", "items": acme},
    ]
    target = _sources(Catalog())
    coa_native.import_coa_native(coa_native.dump(doc), target, NS, principal="R")
    assert target.carried(NS, "dataset:households") == acme and target.carried(NS, "field:households.dma") == acme
    assert coa_native.dump(coa_native.export_coa_native(target, NS, name="tv")) == coa_native.dump(doc)


def test_a_segment_on_an_unreadable_graph_entity_is_a_graph_record() -> None:
    """An unreadable RDF entity makes the segments scoped on it graph-side, in both exports."""
    catalog = _mixed()
    entity = {"name": 3, "identity": {"kind": "RDF_IRI", "class": "https://x.test/E", "memberVariable": "m"}}
    _corrupt(catalog, "entity", "01CORRUPTRDFENTITY00000000F", entity)
    segment = {"name": "bad", "scope": {"entityId": "01CORRUPTRDFENTITY00000000F"}, "parameters": 3}
    _corrupt(catalog, "segment", "01CORRUPTONGRAPHENTITY0000G", segment)
    keys = sorted((e["kind"], e["key"]) for e in coa_native.export_coa_native(catalog, NS, name="tv")["loss"])
    assert keys == [("entity", "01CORRUPTRDFENTITY00000000F"), ("segment", "01CORRUPTONGRAPHENTITY0000G")]
    _, report = ossie.export_ossie(catalog, NS, name="tv")
    reported = {e["object"]: e["message"] for e in report["losses"] if e["reason"] == "corrupt_record"}
    assert coa_native.FORMAT in reported["segment:01CORRUPTONGRAPHENTITY0000G"]
