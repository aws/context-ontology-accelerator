# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On graph, ListSegments alone builds admitted graph calls.

On the affinity and TV demo namespaces (governed documents plus their RDF data on the demo graph seam), every
segment's parameters are filled only from the ListSegments response: a number from its default or bounds, an
entity from its declared allowedValues; one call without a preset and one per preset. Each is admitted and answered
on the graph route, never refused ``unbound_parameter``, ``undeclared_field``, ``invalid_type``, ``unknown_preset``
or ``not_in_enum``.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics, metric_api_handler
from coa_metrics.demo_catalog import LocalSources, load_demo_catalog

from .test_evaluate_metrics_boundaries import AFFINITY
from .test_evaluate_metrics_handler import ROUTE, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.usefixtures("neptune"),
]

NOT_ADMITTED = {"unbound_parameter", "undeclared_field", "invalid_type", "unknown_preset", "not_in_enum"}
DEMOS = {"affinity": (AFFINITY, "affinity_graph", 4), "tv": (AFFINITY.parent / "tv_demo", "tv_graph", 1)}


def _patched(tmp_path: Path, demo: str) -> Any:
    folder, source_id, _ = DEMOS[demo]
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest = tmp_path / "demo.json"
    manifest.write_text(json.dumps({"namespaces": {"N1": {k: str(folder / v) for k, v in files.items()}}}))
    env = {"COA_DEMO_GRAPH_CATALOG": str(manifest), "COA_LOCAL_DEMO": "1"}
    registry = _Sources({source_id: {"sourceId": source_id, "sourceSubType": "RDF_SPARQL"}})
    return patch.dict("os.environ", env, clear=False), patch.object(
        evaluate_metrics, "_sources_registry", return_value=registry
    )


def _discovered(tmp_path: Path, demo: str) -> list[dict[str, Any]]:
    event = {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/segments",
        "pathParameters": {"namespaceId": "N1"},
    }
    env, registry = _patched(tmp_path, demo)
    with env, registry:
        response = metric_api_handler.handler(event, None)
    assert response["statusCode"] == 200, response
    segments: list[dict[str, Any]] = json.loads(response["body"])["segments"]
    return segments


def _filled(parameter: dict[str, Any]) -> Any:
    """A value from the description only: none for a default, else the first allowed value, else the lower bound."""
    if "default" in parameter:
        return None
    if parameter.get("allowedValues"):
        return parameter["allowedValues"][0]
    if parameter["type"] == "number":
        return Decimal(parameter.get("minimum", "0"))
    raise AssertionError(f"{parameter['name']} ({parameter['type']}) cannot be filled from discovery")


def _calls(description: dict[str, Any]) -> list[dict[str, Any]]:
    """One call without a preset and one per preset, built from the description only."""
    out = []
    for preset in [None, *description["presets"]]:
        bound = set(preset["values"]) if preset else set()
        params = {
            p["name"]: v for p in description["parameters"] if p["name"] not in bound and (v := _filled(p)) is not None
        }
        segment = {"segment": description["segmentId"], "params": params}
        segment |= {"preset": preset["name"]} if preset else {}
        out.append({"entity": description["entity"], "segments": [segment], "metrics": ["member_count"]})
    return out


def _evaluate(tmp_path: Path, demo: str, call: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps(call, default=lambda d: float(d) if isinstance(d, Decimal) else d)
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": body}
    env, registry = _patched(tmp_path, demo)
    with env, registry:
        answer: dict[str, Any] = json.loads(evaluate_metrics.handler(event, None)["body"])
    return answer


@pytest.mark.parametrize("demo", sorted(DEMOS))
def test_every_graph_segment_builds_admitted_calls_from_discovery_alone(tmp_path: Path, demo: str) -> None:
    folder, _, segments = DEMOS[demo]
    load_demo_catalog("N1", folder / "demo_catalog.json", LocalSources())
    descriptions = _discovered(tmp_path, demo)
    assert len(descriptions) == segments
    for description in descriptions:
        for call in _calls(description):
            answer = _evaluate(tmp_path, demo, call)
            assert answer.get("code") not in NOT_ADMITTED and answer["status"] == "ok", (call, answer)


@pytest.mark.parametrize("demo", sorted(DEMOS))
def test_each_entity_parameter_lists_its_members(tmp_path: Path, demo: str) -> None:
    load_demo_catalog("N1", DEMOS[demo][0] / "demo_catalog.json", LocalSources())
    entity = [p for d in _discovered(tmp_path, demo) for p in d["parameters"] if p["type"] == "entity"]
    assert entity and all(p.get("allowedValues") for p in entity), entity
