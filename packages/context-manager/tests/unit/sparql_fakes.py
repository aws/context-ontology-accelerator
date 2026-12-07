# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Namespaces and an rdflib-backed query runner shared by the SPARQL tier tests."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.sparql_clients import SparqlClientCache
from coa_serve.tier2.sparql.strategy import SparqlStrategy

EX = "http://example.org/ontology#"
D = "http://example.org/data/"
XSD = "http://www.w3.org/2001/XMLSchema#"


@pytest.fixture
def platform_neptune(monkeypatch):
    monkeypatch.setenv("NEPTUNE_ENDPOINT", "platform.cluster-xyz.us-east-1.neptune.amazonaws.com")


NEPTUNE_HOST = "db.cluster-abc.us-east-1.neptune.amazonaws.com"
CLAIM_PK = "GRAPHCLUSTER#us-east-1#cluster-RES1"


def graph_source(
    source_id="src-g1",
    *,
    namespace="ns-graph-id",
    claim=CLAIM_PK,
    sub_type="RDF_SPARQL",
    queryable=True,
    status=None,
    **config,
):
    return {
        "sourceId": source_id,
        "namespaceId": namespace,
        "graphClusterClaim": claim,
        "sourceSubType": sub_type,
        "queryable": queryable,
        "status": status or ("APPROVED" if queryable else "REGISTERED"),
        "configuration": json.dumps({"store": "neptune", "dataEndpoint": NEPTUNE_HOST, **config}),
    }


def stored_term_strategy(source, translations, client):
    translator = MagicMock(translate=AsyncMock(side_effect=translations))
    claim = {"PK": source["graphClusterClaim"], "namespaceId": source["namespaceId"]}
    registry = MagicMock(
        find_sole_graph_source=AsyncMock(return_value=source), get_graph_cluster_claim=AsyncMock(return_value=claim)
    )
    strategy = SparqlStrategy(
        translator=translator, sources_registry=registry, client_cache=SparqlClientCache(factory=lambda *_: client)
    )
    return strategy, translator, client


def graph_rows(graph: Any, text: str, **query_args: Any) -> list[dict[str, str]]:
    """The answers of ``text`` on ``graph`` as the serve-layer clients shape them: each bound variable as a string."""
    return [{k: str(v) for k, v in r.asdict().items()} for r in graph.query(text, **query_args)]


def graph_ask(graph: Any, text: str, **query_args: Any) -> bool:
    """The answer of the ASK query ``text`` on ``graph``."""
    return bool(graph.query(text, **query_args).askAnswer)
