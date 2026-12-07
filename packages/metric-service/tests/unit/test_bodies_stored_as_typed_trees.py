# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Measure text fixed point; no stored body holds authoring text; no AST node is a sub-SELECT."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest
from coa_common.governed_model import bodies, refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import AGGREGATES, AggMeasure, parse_measure_text
from coa_common.governed_model.sources import Source
from coa_metrics.ossie import _render_measure

pytestmark = pytest.mark.unit

S = "https://example.test/schema/"
SPARQL_TEXT = f'?member <{S}status> ?status .\nFILTER (?status = "completed")'


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in [k, *_strings(v)]]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


@pytest.mark.parametrize("agg", sorted(AGGREGATES))
def test_measure_text_render_parse_fixed_point(agg: str) -> None:
    measure = AggMeasure(agg, "orders.amount")
    text = _render_measure(measure)
    assert parse_measure_text(text) == measure
    assert _render_measure(parse_measure_text(text)) == text


def test_bodies_stored_as_ast_roundtrip_fixed_point_all_languages() -> None:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "status", "datatype": "string"},
                {"name": "amount", "datatype": "decimal"},
            ],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "members",
            "source": {"dataSourceId": "G1", "graphClass": f"{S}Member"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    member = catalog.create_entity(
        "N1", {"name": "member", "identity": {"kind": "RDF_IRI", "class": f"{S}Member", "memberVariable": "member"}}
    )
    sql = catalog.create_segment(
        "N1", {"name": "done", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "status = 'completed'"}}}
    )
    graph = catalog.create_segment(
        "N1",
        {
            "name": "done_members",
            "scope": {"entityId": member.entity_id},
            "body": {"sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": SPARQL_TEXT}},
        },
    )
    metric = catalog.create_metric("N1", {"name": "total", "dataset": "orders", "measure": "SUM(orders.amount)"}, "P")
    stored = [
        json.loads(catalog.raw("N1", "segment", sql.segment_id))["document"]["body"],
        json.loads(catalog.raw("N1", "segment", graph.segment_id))["document"]["body"],
        json.loads(catalog.raw("N1", "metric", metric.metric_id))["document"]["measure"],
    ]
    print("STORED", json.dumps(stored))
    for leaf in (s for body in stored for s in _strings(body)):
        assert not any(mark in leaf for mark in (" = ", "?", "FILTER", "SELECT", "(", "'")), leaf


def test_no_stored_ast_node_is_a_sub_select() -> None:
    nodes = (bodies.Param, bodies.Literal, bodies.Comparison, bodies.SqlBody, bodies.Term, bodies.Triple)
    names = {f.name for n in (*nodes, bodies.GraphFilter, bodies.SparqlBody, AggMeasure) for f in dataclasses.fields(n)}
    print("FIELDS", sorted(names))
    assert not names & {"select", "subquery", "query", "where", "from_", "sql", "text"}
    nested = {"sql": {"predicate": {"all": [{"field": "status", "op": "EQ", "value": {"select": "1"}}]}}}
    with pytest.raises(refusals.ModelError) as caught:
        bodies.decode_body(nested)
    assert (caught.value.code, "'select'" in caught.value.message) == ("schema_validation", True), caught.value
