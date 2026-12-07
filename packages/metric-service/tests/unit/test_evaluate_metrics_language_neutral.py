# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One logical catalog, backed once by SQL and once by SPARQL, answers the same JSON the same way.

The affinity catalog is the graph fixture's (governed documents plus its RDF data) and its SQL twin from the
boundary tests (the same households and scores in an in-memory SQL engine). Each body is sent unchanged to
both; both are admitted alike, and both answers have the same field names, types and members.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_metrics.demo_catalog import LocalSources, load_demo_catalog
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_boundaries import AFFINITY, ID, _sql_catalog, _SqliteExecutor
from .test_evaluate_metrics_handler import PG_ITEM, ROUTE, _Sources
from .test_governed_store import FakeNeptune

pytestmark = [
    pytest.mark.unit,
]

YOUTUBE = {"segment": "appAffinity", "params": {"app": f"{ID}app/youtube", "minScore": 0.5}}
CHATGPT_AD = {"segment": "brandAffinity", "params": {"brand": f"{ID}brand/chatgpt_ad", "minScore": 0.0}}
BODIES: dict[str, dict[str, Any]] = {
    "count": {"entity": "household", "segments": [YOUTUBE], "read": "count"},
    "members": {"entity": "household", "segments": [YOUTUBE], "read": "members", "maxMembers": 40},
    "and": {"entity": "household", "segments": [YOUTUBE, CHATGPT_AD], "segmentLogic": "AND", "read": "count"},
    "or": {"entity": "household", "segments": [YOUTUBE, CHATGPT_AD], "segmentLogic": "OR", "read": "count"},
    "unknown_segment": {"entity": "household", "segments": [{"segment": "nope"}], "read": "count"},
    "unknown_entity": {"entity": "nope", "segments": [YOUTUBE], "read": "count"},
    "bad_logic": {"entity": "household", "segments": [YOUTUBE, CHATGPT_AD], "segmentLogic": "and", "read": "count"},
}


def _event(namespace: str, text: str) -> dict[str, Any]:
    return {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": namespace}, "body": text}


def _graph(tmp_path: Path, text: str, folder: Path = AFFINITY) -> tuple[int, dict[str, Any]]:
    """The graph twin in the same namespace id, on its own store (``folder``: a copy of the affinity fixture)."""
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest = tmp_path / "demo.json"
    manifest.write_text(json.dumps({"namespaces": {"N1": {k: str(folder / v) for k, v in files.items()}}}))
    graph_item = {"sourceId": "affinity_graph", "sourceSubType": "RDF_SPARQL"}
    store = FakeNeptune()
    with (
        patch("coa_metrics.neptune_client._sparql_query", store.query),
        patch("coa_metrics.neptune_client._sparql_update", store.update),
        patch.dict("os.environ", {"COA_DEMO_GRAPH_CATALOG": str(manifest), "COA_LOCAL_DEMO": "1"}, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"affinity_graph": graph_item})),
    ):
        load_demo_catalog("N1", folder / "demo_catalog.json", LocalSources())
        response = evaluate_metrics.handler(_event("N1", text), None)
    return response["statusCode"], json.loads(response["body"])


def _sql(text: str) -> tuple[int, dict[str, Any]]:
    """The SQL twin, on its own store."""
    store = FakeNeptune()
    with (
        patch("coa_metrics.neptune_client._sparql_query", store.query),
        patch("coa_metrics.neptune_client._sparql_update", store.update),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=_SqliteExecutor()),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        _sql_catalog()
        response = evaluate_metrics.handler(_event("N1", text), None)
    return response["statusCode"], json.loads(response["body"])


def _shape(value: Any) -> Any:
    """Field names and JSON types, recursively; list items are merged into one shape."""
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        merged: dict[str, Any] = {}
        for item in value:
            shape = _shape(item)
            merged.update(shape if isinstance(shape, dict) else {"": shape})
        return ["list", merged]
    return type(value).__name__


@pytest.mark.parametrize("name", sorted(BODIES))
def test_the_same_json_is_admitted_and_answered_alike_on_sql_and_sparql(tmp_path: Path, name: str) -> None:
    text = json.dumps(BODIES[name])
    sql_status, sql = _sql(text)
    graph_status, graph = _graph(tmp_path, text)
    assert "status" in sql and "status" in graph, (sql_status, sql, graph_status, graph)
    assert (sql_status, sql["status"], sql.get("code")) == (graph_status, graph["status"], graph.get("code"))
    assert _shape(sql) == _shape(graph), (sql, graph)
    assert sql.get("value") == graph.get("value")
    members = [sorted(m["value"] for m in answer.get("members", [])) for answer in (sql, graph)]
    assert members[0] == members[1]  # each member's ``kind`` is its entity's declared identity (SQL_KEY, RDF_IRI)


def test_the_bodies_cover_answers_and_refusals() -> None:
    statuses = {name: _sql(json.dumps(body))[1]["status"] for name, body in BODIES.items()}
    assert {"ok", "refused"} == set(statuses.values()) and statuses["members"] == statuses["count"] == "ok"
