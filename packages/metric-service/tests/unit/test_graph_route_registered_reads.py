# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""EvaluateMetrics reads a registered graph source's record, config and claim; a SQL entity has no graph files."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from coa_metrics.api import evaluate_metrics, graph_source
from coa_serve.deadline import Deadline

pytestmark = pytest.mark.unit

FILES = (Path("segments.yaml"), Path("sources.json"), Path("measures.json"))


class _Registry:
    def __init__(self) -> None:
        self.reads: list[str] = []

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        self.reads.append(f"source {data_source_id}")
        return {"sourceId": data_source_id, "namespaceId": "ns-1-id"}

    async def get_graph_cluster_claim(self, claim_pk: str) -> dict[str, Any]:
        self.reads.append(f"claim {claim_pk}")
        return {}


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> _Registry:
    """A registered graph source for the call's entity; every read of it is recorded."""
    registry = _Registry()
    monkeypatch.setattr(evaluate_metrics, "_registered_graph_source", lambda *a: ("Customer", "src-g1"))
    monkeypatch.setattr(evaluate_metrics, "_sources_registry", lambda: registry)
    monkeypatch.setattr(graph_source, "usable_config", lambda *a: registry.reads.append("config") or object())
    monkeypatch.setattr(graph_source, "require_claim", lambda *a: registry.reads.append("claim check"))
    monkeypatch.setattr(graph_source, "cluster_claim_pk", lambda item: None)
    monkeypatch.setattr(graph_source, "registered_files", lambda *args, **kwargs: FILES)
    return registry


def _files() -> Any:
    return asyncio.run(evaluate_metrics._registered_graph_files(object(), "ns-1", {}, Path("."), Deadline(budget_s=29)))  # type: ignore[arg-type]


def test_a_registered_graph_source_is_read(registered: _Registry) -> None:
    assert _files() == FILES
    assert registered.reads == ["source src-g1", "config", "claim check"]


def test_a_sql_entity_takes_its_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evaluate_metrics, "_registered_graph_source", lambda *a: None)
    assert _files() is None
