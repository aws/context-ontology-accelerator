# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Namespace relationships from the many side to the one side.

Joins live here, once per namespace, instead of on each metric. The language-neutral
members (``from``, ``to``, ``cardinality``) sit at the top level; the column form
(``fromColumns``/``toColumns``) and the graph form (``graph {predicate, direction}``)
are the per-language path forms. A one-to-many direction is not a declaration: author
it from the many side instead.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from coa_common.governed_model import _shape
from coa_common.governed_model.refusals import SCHEMA_VALIDATION, ModelError

CARDINALITIES = frozenset({"MANY_TO_ONE", "ONE_TO_ONE"})
DIRECTIONS = frozenset({"SUBJECT_TO_OBJECT", "OBJECT_TO_SUBJECT"})


@dataclass(frozen=True)
class GraphPath:
    """The graph path form: one trusted predicate and its direction."""

    predicate: str
    direction: str


@dataclass(frozen=True)
class Relationship:
    """A many-to-one (or one-to-one) relationship between two datasets of one namespace."""

    name: str
    from_dataset: str
    to_dataset: str
    cardinality: str
    from_columns: tuple[str, ...] = ()
    to_columns: tuple[str, ...] = ()
    graph: GraphPath | None = None
    demoted: bool = False
    warnings: tuple[str, ...] = ()


def _columns(doc: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if "fromColumns" not in doc and "toColumns" not in doc:
        return (), ()
    left = tuple(_shape.ident(c, "fromColumns[]") for c in _shape.listed(doc.get("fromColumns"), "fromColumns"))
    right = tuple(_shape.ident(c, "toColumns[]") for c in _shape.listed(doc.get("toColumns"), "toColumns"))
    if len(left) != len(right):
        raise ModelError(SCHEMA_VALIDATION, "fromColumns and toColumns must have the same length")
    return left, right


def _graph(value: Any) -> GraphPath | None:
    if value is None:
        return None
    doc = _shape.mapping(value, "relationship.graph")
    _shape.members(doc, "relationship.graph", ("predicate", "direction"))
    return GraphPath(
        _shape.iri(doc["predicate"], "relationship.graph.predicate"),
        _shape.choice(doc["direction"], DIRECTIONS, "relationship.graph.direction"),
    )


def decode_relationship(value: Any) -> Relationship:
    """Admit a relationship document (lookup-free checks only), or raise ``ModelError``."""
    doc = _shape.mapping(value, "relationship")
    _shape.members(doc, "relationship", ("name", "from", "to", "cardinality"), ("fromColumns", "toColumns", "graph"))
    left, right = _columns(doc)
    graph = _graph(doc.get("graph"))
    if not left and graph is None:
        raise ModelError(SCHEMA_VALIDATION, "a relationship needs a column form or a graph form")
    return Relationship(
        name=_shape.ident(doc["name"], "relationship.name"),
        from_dataset=_shape.ident(doc["from"], "relationship.from"),
        to_dataset=_shape.ident(doc["to"], "relationship.to"),
        cardinality=_shape.choice(doc["cardinality"], CARDINALITIES, "relationship.cardinality"),
        from_columns=left,
        to_columns=right,
        graph=graph,
    )


def encode_relationship(relationship: Relationship) -> dict[str, Any]:
    """The canonical stored document."""
    out: dict[str, Any] = {
        "name": relationship.name,
        "from": relationship.from_dataset,
        "to": relationship.to_dataset,
        "cardinality": relationship.cardinality,
    }
    if relationship.from_columns:
        out["fromColumns"] = list(relationship.from_columns)
        out["toColumns"] = list(relationship.to_columns)
    if relationship.graph is not None:
        out["graph"] = {"predicate": relationship.graph.predicate, "direction": relationship.graph.direction}
    return out
