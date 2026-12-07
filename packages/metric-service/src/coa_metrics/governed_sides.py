# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which side, graph or relational, each governed object is on, and the sources stored documents name.

Every export reads these: OSI 1.0 and the COA-native format, and the governed deletes that re-check sources.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from coa_common.governed_model.bodies import SqlBody
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import Dataset
from coa_common.governed_model.entities import Entity, RdfIriIdentity
from coa_common.governed_model.segments import Segment


def field_segment(segment: Segment, dataset: Dataset) -> bool:
    """An unparameterized SQL segment over one dataset's own columns exports as a Boolean field."""
    return (
        isinstance(segment.body, SqlBody)
        and segment.scope.dataset == dataset.name
        and not segment.parameters
        and not segment.presets
        and dataset.source.table is not None
        and dataset.field(segment.name) is None
    )


@dataclass(frozen=True)
class GraphObjects:
    """The keys of a namespace's graph objects, which go to the COA-native format and never to Ossie."""

    datasets: frozenset[str]
    entities: frozenset[str]
    relationships: frozenset[str]
    segments: frozenset[str]
    metrics: frozenset[str]

    def keys(self) -> set[tuple[str, str]]:
        """(kind, key) of every graph object, as the catalog lists records."""
        kinds = {"dataset": self.datasets, "entity": self.entities, "relationship": self.relationships}
        kinds |= {"segment": self.segments, "metric": self.metrics}
        return {(kind, key) for kind, keys in kinds.items() for key in keys}


def graph_objects(catalog: Catalog, namespace: str) -> GraphObjects:
    """Graph datasets, the entities on them, and every relationship, segment and metric that reaches them."""
    datasets = [d for d in catalog.datasets(namespace) if d.source.graph_class is not None]
    names = frozenset(d.name for d in datasets)
    entities = frozenset(e.entity_id for e in catalog.entities(namespace) if any(anchored(e, d) for d in datasets))
    relationships = frozenset(
        r.name
        for r in catalog.relationships(namespace)
        if (r.graph is not None and not r.from_columns) or {r.from_dataset, r.to_dataset} & names
    )
    segments = frozenset(
        s.segment_id
        for s in catalog.segments(namespace)
        if s.scope.dataset in names or s.scope.entity_id in entities or not isinstance(s.body, SqlBody)
    )
    metrics = frozenset(
        m.metric_id
        for m in catalog.metrics(namespace)
        if m.dataset in names or any(f.segment_id in segments for f in m.filters)
    )
    return GraphObjects(names, entities, relationships, segments, metrics)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _raw_document(catalog: Catalog, namespace: str, kind: str, key: str) -> dict[str, Any]:
    """An unreadable record's stored document, as far as it parses (empty when it does not)."""
    try:
        document = json.loads(catalog.raw(namespace, kind, key)).get("document")
    except (ValueError, AttributeError, KeyError):
        return {}
    return document if isinstance(document, dict) else {}


def _side_of_dataset(d: dict[str, Any], g: GraphObjects) -> bool | None:
    source = _mapping(d.get("source"))
    return True if "graphClass" in source else False if "table" in source else None


def _side_of_entity(d: dict[str, Any], g: GraphObjects) -> bool | None:
    kind = _mapping(d.get("identity")).get("kind")
    return {"RDF_IRI": True, "SQL_KEY": False}.get(str(kind))


def _side_of_relationship(d: dict[str, Any], g: GraphObjects) -> bool | None:
    if "graph" in d or {d.get("from"), d.get("to")} & g.datasets:
        return True
    return False if d.get("from") and d.get("to") else None


def _side_of_segment(d: dict[str, Any], g: GraphObjects) -> bool | None:
    scope, body = _mapping(d.get("scope")), _mapping(d.get("body"))
    if scope.get("dataset") in g.datasets or scope.get("entityId") in g.entities or "sparql" in body:
        return True
    return False if "sql" in body or "sqlText" in body else None


def _side_of_metric(d: dict[str, Any], g: GraphObjects) -> bool | None:
    if d.get("dataset") in g.datasets:
        return True
    return False if d.get("dataset") or "sqlStatement" in _mapping(d.get("measure")) else None


SIDES: dict[str, Callable[[dict[str, Any], GraphObjects], bool | None]] = {
    "dataset": _side_of_dataset,
    "entity": _side_of_entity,
    "relationship": _side_of_relationship,
    "segment": _side_of_segment,
    "metric": _side_of_metric,
}


def classifying_objects(catalog: Catalog, namespace: str, graph: GraphObjects) -> GraphObjects:
    """``graph`` plus the unreadable datasets and entities whose documents name a graph side.

    What an unreadable graph dataset holds, or what is scoped on an unreadable RDF entity, is graph-side too.
    """
    unreadable = [row for row in catalog.listing(namespace) if row.status != "ok" and row.kind in ("dataset", "entity")]
    side = {"dataset": _side_of_dataset, "entity": _side_of_entity}
    graph_keys = {
        (row.kind, row.key)
        for row in unreadable
        if side[row.kind](_raw_document(catalog, namespace, row.kind, row.key), graph)
    }
    datasets = frozenset(key for kind, key in graph_keys if kind == "dataset")
    entities = frozenset(key for kind, key in graph_keys if kind == "entity")
    return replace(graph, datasets=graph.datasets | datasets, entities=graph.entities | entities)


def classify_unreadable(catalog: Catalog, namespace: str, row: dict[str, Any], graph: GraphObjects) -> str:
    """``graph``, ``relational`` or ``unknown``, from what an unreadable record's stored document plainly names.

    A graph record is the COA-native document's loss, which Ossie points to; a relational one is Ossie's, and an
    unknown one both exports report. Pass ``classifying_objects``.
    """
    side = SIDES.get(row["kind"])
    found = side(_raw_document(catalog, namespace, row["kind"], row["key"]), graph) if side else None
    return "unknown" if found is None else "graph" if found else "relational"


def document_source_id(kind: Any, document: Any) -> str | None:
    """The source a dataset, or a SQL-statement, fragment or SPARQL-statement metric document names."""
    if kind == "dataset":
        held = _mapping(document).get("source")
    elif kind == "metric":
        measure = _mapping(_mapping(document).get("measure"))
        held = next((measure[f] for f in ("sqlStatement", "fragment", "sparqlStatement") if f in measure), None)
    else:
        return None
    source_id = _mapping(held).get("dataSourceId")
    return source_id if isinstance(source_id, str) else None


def anchored(entity: Entity, dataset: Dataset) -> bool:
    """Whether an entity's identity is anchored on the dataset (its table or its graph class)."""
    identity = entity.identity
    anchor = identity.class_iri if isinstance(identity, RdfIriIdentity) else identity.dataset
    return anchor in (dataset.name, dataset.source.graph_class)


def named_source_ids(catalog: Catalog, namespace: str) -> set[str]:
    """The sources the namespace's stored datasets and SQL-statement metrics name."""
    return {
        source_id
        for row in catalog.listing(namespace)
        if row.status == "ok" and (source_id := document_source_id(row.kind, catalog.stored_document(namespace, row)))
    }
