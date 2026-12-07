# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed namespaces and metric records that the export, import and catalog tests seed with.

Through the API: the affinity graph demo and a small SQL workspace, loaded by the governed-model import
(``_graph_only``, ``_mixed``) and read back through ``_send``. On a bare catalog: the TV graph demo, alone or with
an SQL dataset and metric (``_graph_only_catalog``, ``_mixed_catalog``). And the two metric records CreateMetric
takes, one SQL and one fragment (``SQL_RECORD``, ``FRAGMENT_RECORD``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import encode_dataset
from coa_common.governed_model.entities import encode_entity
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.metrics import encode_metric
from coa_common.governed_model.relationships import encode_relationship
from coa_common.governed_model.segments import encode_segment
from coa_common.governed_model.sources import Source, source_from_record
from coa_metrics.api import evaluate_metrics

from .interchange_fixtures import dispatch

FIXTURES = Path(__file__).resolve().parent / "fixtures"
AFFINITY = json.loads((FIXTURES / "affinity_demo" / "demo_catalog.json").read_text())
GRAPH_SOURCE = AFFINITY["source"]
SQL_SOURCE = {"sourceId": "orders_db", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
SQL_DOCUMENTS = [
    {
        "kind": "dataset",
        "key": "orders",
        "document": {
            "name": "orders",
            "source": {"dataSourceId": "orders_db", "table": "sales.orders"},
            "primaryKey": ["order_id"],
            "fields": [{"name": "order_id", "datatype": "string"}, {"name": "amount", "datatype": "decimal"}],
        },
    },
    {
        "kind": "metric",
        "key": "revenue",
        "document": {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}},
    },
]
EXPORT_NATIVE = "/namespaces/{namespaceId}/export-metrics?documentFormat=coa-native"
NAMESPACES = {"N1", "N3"}


class _Sources:
    def __init__(self, items: dict[str, dict[str, Any]]) -> None:
        self.items = items

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        item = self.items.get(data_source_id, {})
        return {**item, "status": item.get("status", "APPROVED")} if item else {}  # a verified source

    lookup_source = get_source

    async def namespace_exists(self, namespace: str) -> bool:
        return namespace in NAMESPACES


REGISTRY = _Sources({GRAPH_SOURCE["sourceId"]: GRAPH_SOURCE, SQL_SOURCE["sourceId"]: SQL_SOURCE})


def _send(
    method: str, resource: str, namespace: str, body: object = None, query: dict[str, str] | None = None
) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": namespace},
        "queryStringParameters": query,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with patch.object(evaluate_metrics, "_sources_registry", return_value=REGISTRY):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _load(namespace: str, source: dict[str, Any], documents: list[dict[str, Any]]) -> None:
    body = {"dataSourceId": source["sourceId"], "documents": documents, "loss": []}
    status, answer = _send(
        "POST", "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents", namespace, body
    )
    assert status == 200, answer


def _graph_only(namespace: str = "N1") -> None:
    _load(namespace, GRAPH_SOURCE, AFFINITY["documents"])


def _mixed(namespace: str = "N1") -> None:
    _graph_only(namespace)
    _load(namespace, SQL_SOURCE, SQL_DOCUMENTS)


NS = "N1"
DEMO_CATALOG = FIXTURES / "tv_demo" / "demo_catalog.json"


def _demo_source() -> Source:
    return source_from_record(json.loads(DEMO_CATALOG.read_text())["source"])


def _sources(catalog: Catalog) -> Catalog:
    catalog.register_source(NS, _demo_source())
    catalog.register_source(NS, Source("S1", "sql", "TRINO"))
    return catalog


def _graph_only_catalog() -> Catalog:
    doc = json.loads(DEMO_CATALOG.read_text())
    catalog = _sources(Catalog())
    import_namespace(catalog, NS, {"documents": doc["documents"], "loss": doc.get("loss", [])}, principal="R")
    return catalog


def _mixed_catalog() -> Catalog:
    catalog = _graph_only_catalog()
    catalog.create_dataset(
        NS,
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "sales.orders"},
            "primaryKey": ["order_id"],
            "fields": [{"name": "order_id", "datatype": "string"}, {"name": "amount", "datatype": "decimal"}],
        },
    )
    catalog.create_metric(
        NS, {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    return catalog


def _governed(catalog: Catalog) -> dict[str, Any]:
    """Every governed object of the namespace, with its id: equal means the round trip lost nothing."""
    return {
        "datasets": sorted((encode_dataset(d) for d in catalog.datasets(NS)), key=lambda d: d["name"]),
        "relationships": sorted((encode_relationship(r) for r in catalog.relationships(NS)), key=lambda r: r["name"]),
        "entities": sorted((e.entity_id, encode_entity(e)) for e in catalog.entities(NS)),
        "segments": sorted((s.segment_id, json.dumps(encode_segment(s), sort_keys=True)) for s in catalog.segments(NS)),
        "metrics": sorted((m.metric_id, json.dumps(encode_metric(m), sort_keys=True)) for m in catalog.metrics(NS)),
    }


SQL_RECORD = {
    "name": "order_count",
    "description": "Orders placed",
    "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT COUNT(order_id) FROM orders"}]},
    "dataSourceId": "ds-1",
    "sourceTable": "orders",
}
FRAGMENT_RECORD = {
    "name": "affinity_to",
    "description": "Members with an affinity to a topic",
    "dataSourceId": "ds-1",
    "sourceTable": "members",
    "fragment": {
        "memberKey": "m.id",
        "joins": [
            {
                "table": "affinities",
                "alias": "a",
                "on": [{"left": "a.member_id", "right": "m.id"}],
                "relationship": "ONE_TO_MANY",
            }
        ],
        "filters": [{"column": "a.topic_id", "op": "EQ", "param": "topic"}],
        "parameters": [{"name": "topic", "type": "ENTITY"}],
    },
}
