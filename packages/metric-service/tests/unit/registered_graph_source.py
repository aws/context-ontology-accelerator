# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A registered RDF_SPARQL source and the deployed graph route's recording entry point, for the route tests.

Shared by test_graph_route_registered_allowlist.py and test_graph_source_usable.py. It imports nothing from the graph
prototype, so a test that uses only these runs in ms-unit-plain (no ``coa_metric_graph`` on the path).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics

from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources

REPO = Path(__file__).resolve().parents[4]
AFFINITY = REPO / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity"
if not AFFINITY.exists():
    pytest.skip(f"{AFFINITY} is not in the public mirror", allow_module_level=True)
CATALOG = json.loads((AFFINITY / "demo_catalog.json").read_text())
BUNDLED_SOURCES = json.loads((AFFINITY / "prototype" / "sources.json").read_text())["sources"]["affinity"]
GRAPH = BUNDLED_SOURCES["graph"]
CLUSTER_HASH = "examplehash1"  # a placeholder for one account and region's cluster suffix; no deployment's own
CLUSTER_DOMAIN = f"{CLUSTER_HASH}.us-west-2.neptune.amazonaws.com"  # every cluster in that account and region shares it
HOST = f"coa-dev-neptune.cluster-{CLUSTER_DOMAIN}"
SCHEMA = "https://example.test/affinity/schema/"
CONSOLE_AUTHORIZER = {"principalId": "console-user", "canViewSource": "true", "canViewOntology": "true"}
SOURCE_ID = "ab2b5c4f-4cdb-4efb-bc16-58b964008856"
NS = "N1"
CLAIM_PK = "GRAPHCLUSTER#us-west-2#coa-dev-neptune"  # graph-verify's claim on HOST's cluster, held by NS


def _row(**configuration: Any) -> dict[str, Any]:
    config = {
        "store": "neptune",
        "dataEndpoint": HOST,
        "region": "us-west-2",
        "dataNamedGraph": GRAPH,
        "authMode": "sigv4",
        "allowedPredicates": BUNDLED_SOURCES["allowed_predicates"],
        "predicatePolicy": BUNDLED_SOURCES["predicate_policy"],
        **configuration,
    }
    return {
        "sourceId": SOURCE_ID,
        "namespaceId": NS,
        "name": "affinity-graph",
        "sourceType": "DATABASE",
        "sourceSubType": "RDF_SPARQL",
        "status": "APPROVED",
        "queryable": True,
        "graphClusterClaim": CLAIM_PK,
        "configuration": json.dumps({k: v for k, v in config.items() if v is not None}),
    }


def _documents() -> list[dict[str, Any]]:
    text = json.dumps(CATALOG["documents"]).replace('"affinity_graph"', json.dumps(SOURCE_ID))
    return list(json.loads(text))


def _send(resource: str, body: object, row: dict[str, Any], env: dict[str, str] | None = None) -> tuple[int, Any]:
    event = {
        "httpMethod": "POST",
        "resource": resource,
        "pathParameters": {"namespaceId": NS},
        "body": json.dumps(body),
        "requestContext": {"authorizer": CONSOLE_AUTHORIZER},
    }
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({SOURCE_ID: row})),
        patch.dict("os.environ", env or {}),
    ):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _recording_entry_point(tmp_path: Path) -> tuple[ModuleType, list[dict[str, Path]]]:
    calls: list[dict[str, Path]] = []
    module = ModuleType("coa_metric_graph.deployed")

    def evaluate_graph(metrics: Path, sources: Path, measures: Path, **kwargs: Any) -> dict[str, Any]:
        kept = tmp_path / f"call{len(calls)}"
        kept.mkdir()
        for path in (metrics, sources, measures):
            shutil.copy(path, kept / Path(path).name)
        for extra in Path(sources).parent.glob("*.trig"):
            shutil.copy(extra, kept / extra.name)
        calls.append({"metrics": kept / Path(metrics).name, "sources": kept / Path(sources).name,
                      "measures": kept / Path(measures).name})  # fmt: skip
        return {"status": "ok", "members": [], "query": "SELECT ?member {}"}

    module.evaluate_graph = evaluate_graph  # type: ignore[attr-defined]
    return module, calls
