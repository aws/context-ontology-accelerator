# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The deployed graph route re-reads the source's cluster claim before it answers, as serve does before every query.

APPROVED alone is not enough: a source approved before claims existed, or one whose claim row was deleted, could
otherwise be served while another namespace claims the same cluster.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from coa_metrics.api import evaluate_metrics, graph_source
from coa_serve.deadline import Deadline

pytestmark = pytest.mark.unit

NS_ID = "ns-1-id"
CLAIM_PK = "GRAPHCLUSTER#us-west-2#coa-dev-neptune"
FILES = (Path("segments.yaml"), Path("sources.json"), Path("measures.json"))


def _item(**overrides: Any) -> dict[str, Any]:
    return {"sourceId": "src-g1", "namespaceId": NS_ID, "graphClusterClaim": CLAIM_PK, **overrides}


class _Registry:
    def __init__(self, item: dict[str, Any], claim: dict[str, Any] | Exception) -> None:
        self.item, self.claim, self.claims_read = item, claim, []

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return self.item

    async def get_graph_cluster_claim(self, claim_pk: str) -> dict[str, Any]:
        self.claims_read.append(claim_pk)
        if isinstance(self.claim, Exception):
            raise self.claim
        return self.claim


@pytest.fixture
def route(monkeypatch: pytest.MonkeyPatch):
    def install(item: dict[str, Any], claim: dict[str, Any] | Exception) -> _Registry:
        registry = _Registry(item, claim)
        monkeypatch.setattr(evaluate_metrics, "_registered_graph_source", lambda *a: ("Customer", "src-g1"))
        monkeypatch.setattr(evaluate_metrics, "_sources_registry", lambda: registry)
        monkeypatch.setattr(graph_source, "usable_config", lambda *a: object())
        monkeypatch.setattr(graph_source, "registered_files", lambda *args, **kwargs: FILES)
        return registry

    return install


def _files() -> Any:
    return asyncio.run(evaluate_metrics._registered_graph_files(object(), "ns-1", {}, Path("."), Deadline(budget_s=29)))  # type: ignore[arg-type]


def test_a_source_whose_namespace_holds_the_claim_is_served(route) -> None:
    registry = route(_item(), {"PK": CLAIM_PK, "namespaceId": NS_ID})
    assert _files() == FILES
    assert registry.claims_read == [CLAIM_PK]


@pytest.mark.parametrize(
    ("item", "claim"),
    [
        (_item(), {"PK": CLAIM_PK, "namespaceId": "another-namespace"}),
        (_item(), {}),
        ({k: v for k, v in _item().items() if k != "graphClusterClaim"}, {"PK": CLAIM_PK, "namespaceId": NS_ID}),
        (_item(graphClusterClaim="NS#ns-1-id"), {"PK": CLAIM_PK, "namespaceId": NS_ID}),
    ],
    ids=["claimed by another namespace", "claim row deleted", "no claim noted", "not a claim key"],
)
def test_a_source_its_namespace_does_not_hold_the_cluster_claim_for_is_refused(route, item, claim) -> None:
    route(item, claim)
    with pytest.raises(graph_source.GraphSourceUnusable, match="graph source"):
        _files()


def test_a_claim_that_cannot_be_read_is_unavailable_not_served(route) -> None:
    route(_item(), RuntimeError("throttled"))
    with pytest.raises(evaluate_metrics._Unavailable):
        _files()
