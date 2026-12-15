# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The COA-native export: a namespace's graph definitions (``governed_sides.graph_objects``), losslessly, with ids.

SQL definitions live in Ossie; the two documents together hold a mixed namespace's whole model, and the export
carries graph objects only. Import is all or nothing: a file not in this format at this version is refused before a
record is written. SQL definitions in a file refuse the entire atomic attempt with ``sql_in_coa_native``;
Ossie is their encoding. Graph documents and extension passthrough remain lossless.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

import structlog
from coa_common.governed_model import _shape
from coa_common.governed_model.catalog import KINDS, Catalog
from coa_common.governed_model.legacy import export_namespace, import_namespace
from coa_common.governed_model.refusals import UNDECLARED_FIELD, ModelError

from coa_metrics import interchange_sources, sql_contract
from coa_metrics.governed_sides import (
    GraphObjects,
    classify_unreadable,
    classifying_objects,
    document_source_id,
    graph_objects,
)
from coa_metrics.osi_parser import dump_yaml_text
from coa_metrics.ossie import INVALID_SHAPE, UNSUPPORTED_VERSION, load

logger = structlog.get_logger(__name__)

SQL_IN_COA_NATIVE = (
    "an SQL definition in a COA-native file: COA-native carries graph definitions; use ImportMetrics/ExportMetrics "
    "with documentFormat=ossie for SQL definitions"
)

FORMAT = "coa-native-governed-model"
SCHEMA_ID = "urn:coa:schema:governed-model:1"
FORMAT_VERSION = 1
_MARKER = {"format": FORMAT, "schema": SCHEMA_ID, "formatVersion": FORMAT_VERSION}
_KEYS = frozenset(
    {"format", "schema", "formatVersion", "name", "documents", "loss", "carried", "unclassified", "sources"}
)


def export_coa_native(
    catalog: Catalog, namespace: str, name: str, *, source_rows: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """Every graph object of ``namespace`` as its stored document with its id.

    ``loss`` (graph-relevant unreadable records) blocks the import; ``unclassified`` is reported but not blocking.
    ``sources`` names each referenced source so the file imports into another namespace by source name.
    """
    graph = graph_objects(catalog, namespace)
    exported = export_namespace(catalog, namespace)
    graph_keys = graph.keys()
    documents = [d for d in exported["documents"] if (d["kind"], d["key"]) in graph_keys]
    classifying = classifying_objects(catalog, namespace, graph)
    kinds = {(r["kind"], r["key"]): classify_unreadable(catalog, namespace, r, classifying) for r in exported["loss"]}
    loss = [row for row in exported["loss"] if kinds[(row["kind"], row["key"])] == "graph"]
    unclassified = [row for row in exported["loss"] if kinds[(row["kind"], row["key"])] == "unknown"]
    carried = [
        {"path": path, "items": items}
        for path in sorted(_graph_paths(catalog, namespace, graph))
        if (items := catalog.carried(namespace, path))
    ]
    head = {"format": FORMAT, "schema": SCHEMA_ID, "formatVersion": FORMAT_VERSION, "name": name}
    referenced = {source_id for d in documents if (source_id := document_source_id(d["kind"], d["document"]))}
    sources = interchange_sources.entries(source_rows or {}, referenced)
    optional = {"carried": carried, "unclassified": unclassified, "sources": sources}
    return {**head, "documents": documents, "loss": loss} | {k: v for k, v in optional.items() if v}


def _graph_paths(catalog: Catalog, namespace: str, graph: GraphObjects) -> set[str]:
    """The object paths other vendors' items are carried under, for the graph objects (ossie's path forms)."""
    paths = {f"relationship:{name}" for name in graph.relationships}
    paths |= {f"metric:{m.name}" for m in catalog.metrics(namespace) if m.metric_id in graph.metrics}
    for d in catalog.datasets(namespace):
        if d.name in graph.datasets:
            paths |= {f"dataset:{d.name}"} | {f"field:{d.name}.{f.name}" for f in d.fields}
    return paths


def rewrite_source_ids(doc: dict[str, Any], mapping: Mapping[str, str]) -> dict[str, Any]:
    """``doc`` with each document's ``dataSourceId`` mapped to the importing namespace's source.

    A documents list or item of another shape is left as it is, for the import to refuse.
    """
    if not isinstance(doc.get("documents"), list):
        return doc
    documents = [
        {**item, "document": interchange_sources.rewritten(item.get("document"), mapping)}
        if isinstance(item, dict)
        else item
        for item in doc["documents"]
    ]
    return {**doc, "documents": documents}


def dump(doc: dict[str, Any]) -> str:
    """Deterministic serialization."""
    return json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def dump_yaml(doc: dict[str, Any]) -> str:
    """The same document in YAML (sorted keys), which :func:`import_coa_native` reads as it reads the JSON."""
    return dump_yaml_text(doc, sort_keys=True)


def one_object(doc: dict[str, Any], kind: str, key: str) -> dict[str, Any] | None:
    """The export ``doc`` cut to one document: its head, that document and the sources it references; None if absent."""
    document = next((d for d in doc["documents"] if d["kind"] == kind and d["key"] == key), None)
    if document is None:
        return None
    referenced = document_source_id(kind, document["document"])
    sources = [s for s in doc.get("sources", []) if s.get("dataSourceId") == referenced]
    head = {k: doc[k] for k in ("format", "schema", "formatVersion", "name")}
    return {**head, "documents": [document], "loss": [], **({"sources": sources} if sources else {})}


def _unsupported_message(unsupported: list[tuple[str, Any, Any]]) -> str:
    """One sentence naming each marker the file has and the one this service supports."""
    has = " and ".join(f"its {key} is {_shown(got)}" for key, got, _ in unsupported)
    supports = " and ".join(f"{key} {_shown(want)}" for key, _, want in unsupported)
    return f"This COA-native file cannot be imported: {has}; this service supports {supports}."


_SHOWN = 60


def _shown(value: Any) -> str:
    if value is None:
        return "missing"
    try:
        shown = json.dumps(value, ensure_ascii=False, default=str)
    except (RecursionError, ValueError):  # nested too deep, or an int of more digits than Python writes out
        return f"a {type(value).__name__}"
    return f"{shown[: _SHOWN - 2]}…{shown[-1]}" if len(shown) > _SHOWN else shown


def _check(doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ModelError(INVALID_SHAPE, "a COA-native document is one JSON object")
    unsupported = [(key, doc.get(key), want) for key, want in _MARKER.items() if doc.get(key) != want]
    if unsupported:
        raise ModelError(UNSUPPORTED_VERSION, _unsupported_message(unsupported))
    unknown = sorted(set(doc) - _KEYS, key=str)  # key=str: YAML keys may be null or numbers
    if unknown:
        raise ModelError(UNDECLARED_FIELD, f"a {FORMAT} document does not declare {_shape.listing(unknown)}")
    if not isinstance(doc.get("documents"), list) or not isinstance(doc.get("loss", []), list):
        raise ModelError(INVALID_SHAPE, f"a {FORMAT} document needs a documents list")
    if not all(isinstance(d, dict) and isinstance(d.get("kind"), str) and d["kind"] in KINDS for d in doc["documents"]):
        kinds = ", ".join(KINDS)
        raise ModelError(INVALID_SHAPE, f"each {FORMAT} document item is an object of a known kind ({kinds})")
    if any(
        isinstance(d, dict) and d.get("key") is not None and not isinstance(d["key"], str) for d in doc["documents"]
    ):
        raise ModelError(INVALID_SHAPE, f"a {FORMAT} document key is text, or null for a new key")
    return doc


def import_coa_native(
    text: str, catalog: Catalog, namespace: str, principal: str, hidden: Callable[[str], bool] = lambda _: False
) -> dict[str, Any]:
    """Import a COA-native document into ``namespace``, keeping ids, all or nothing.

    A carried item on a path ``hidden`` names is checked but not written: the caller can't change an object it can't
    see. A file containing an SQL record is refused before the transaction commits.
    """
    doc = _check(load(text))
    sql_contract.require_statements(doc["documents"])
    loss = doc.get("loss", [])
    reports: list[dict[str, Any]] = []
    before = set(catalog.record_keys(namespace))

    def write() -> None:
        reports.append(import_namespace(catalog, namespace, {"documents": doc["documents"], "loss": loss}, principal))
        sql = _sql_records(catalog, namespace, doc["documents"], _minted(catalog, namespace, before))
        if sql:
            raise ModelError("sql_in_coa_native", SQL_IN_COA_NATIVE)
        for item in doc.get("carried", []):
            path, items = _shape_text(item, "path"), _shape_items(item)
            if not hidden(path):
                catalog.carry(namespace, path, items)

    try:
        with catalog.tolerating_ambiguity():  # an export carries what its catalog held, ambiguity and all
            catalog.atomically(write)
    except (KeyError, TypeError, AttributeError, IndexError) as exc:
        logger.warning("coa_native_malformed_item", namespace=namespace, error=type(exc).__name__)
        raise ModelError(INVALID_SHAPE, f"a {FORMAT} document item is malformed, so nothing is imported") from exc
    return {**reports[0], "loss": loss, "warnings": []}


def _minted(catalog: Catalog, namespace: str, before: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """The key each object the import created got, by (kind, name): a document without a key is found by it."""
    new = [row for row in catalog.listing(namespace) if (row.kind, row.key) not in before and row.status != "corrupt"]
    return {(row.kind, str(catalog.stored_document(namespace, row).get("name", row.key))): row.key for row in new}


def _sql_records(
    catalog: Catalog, namespace: str, documents: list[dict[str, Any]], minted: dict[tuple[str, str], str]
) -> list[dict[str, str]]:
    """A warning for each imported document that is not a graph object (by :func:`graph_objects`), logged too."""
    graph = graph_objects(catalog, namespace).keys()
    warnings = []
    for item in documents:
        named = item["document"].get("name", item["key"])
        key = item["key"] or minted.get((item["kind"], str(named)))
        if (item["kind"], key) in graph:
            continue
        name = f"{item['kind']}:{named}"
        logger.warning("coa_native_sql_record", namespace=namespace, object=name)
        warnings.append(
            {"object": name, "path": item["kind"], "reason": "sql_in_coa_native", "message": SQL_IN_COA_NATIVE}
        )
    return warnings


def _shape_text(item: Any, key: str) -> str:
    value = item.get(key) if isinstance(item, dict) else None
    if not isinstance(value, str):
        raise ModelError(INVALID_SHAPE, f"a {FORMAT} carried entry needs a {key} string")
    return value


def _shape_items(item: dict[str, Any]) -> list[dict[str, Any]]:
    items = item.get("items")
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ModelError(INVALID_SHAPE, f"a {FORMAT} carried entry needs an items list")
    return items
