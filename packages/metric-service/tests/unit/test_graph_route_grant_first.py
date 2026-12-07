# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A caller whose grant keeps it off a registered graph source learns nothing about that source.

EvaluateMetrics checks the caller's data grant against the entity's registered graph source before it reads the
source: no registry read, no cluster claim, no source name or status in the refusal. The caller gets the same
``guard_denied`` the demo graph route gives a restricted caller, whatever the source's state.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from coa_metrics.api import evaluate_metrics, graph_source
from coa_serve.deadline import Deadline

pytestmark = pytest.mark.unit

FILES = (Path("segments.yaml"), Path("sources.json"), Path("measures.json"))
PENDING = "graph source 'Sales graph' (src-g1) is PENDING, not APPROVED"
RESTRICTED = {"tableAllowlist": ["orders"]}


class _Registry:
    def __init__(self) -> None:
        self.reads: list[str] = []

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        self.reads.append(f"source {data_source_id}")
        return {"sourceId": data_source_id, "namespaceId": "ns-1-id", "status": "PENDING"}

    async def get_graph_cluster_claim(self, claim_pk: str) -> dict[str, Any]:
        self.reads.append(f"claim {claim_pk}")
        return {}


class _Grant:
    def __init__(self, profile: dict[str, Any] | None) -> None:
        self.data_profile = profile


def _pending(*_: Any) -> object:
    raise graph_source.GraphSourceUnusable(PENDING)


@pytest.fixture
def pending_source(monkeypatch: pytest.MonkeyPatch) -> tuple[_Registry, list[object]]:
    """A registered graph source for the call's entity, not yet approved; every read of it is recorded."""
    registry = _Registry()
    answered: list[object] = []

    async def catalog(*_: Any, **__: Any) -> object:
        return object()

    async def answer(*args: Any, **kwargs: Any) -> dict[str, Any]:
        answered.append(args)
        return {"status": "ok", "value": "1", "answerExecutions": 1}

    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "metric-api")  # the registered route answers in the Lambda only
    monkeypatch.setattr(evaluate_metrics, "_registered_graph_source", lambda *a: ("Customer", "src-g1"))
    monkeypatch.setattr(evaluate_metrics, "_sources_registry", lambda: registry)
    monkeypatch.setattr(graph_source, "usable_config", _pending)
    monkeypatch.setattr(graph_source, "cluster_claim_pk", lambda item: None)
    monkeypatch.setattr(graph_source, "registered_files", lambda *a: FILES)
    monkeypatch.setattr(evaluate_metrics, "_demo_files", lambda namespace: (None, False))
    monkeypatch.setattr(evaluate_metrics, "_namespace_catalog", catalog)
    monkeypatch.setattr(evaluate_metrics, "_route_serves_groups", lambda *_: False)
    monkeypatch.setattr(evaluate_metrics, "_answer", answer)
    return registry, answered


async def _evaluate(profile: dict[str, Any] | None) -> dict[str, Any]:
    return await evaluate_metrics._evaluate(
        "ns-1",
        {"metrics": ["member_count"], "entity": "Customer"},
        Deadline(budget_s=29),
        ([], {}),
        lambda serves: None,
        grant=_Grant(profile),  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_a_restricted_caller_is_denied_before_the_source_is_read(
    pending_source: tuple[_Registry, list[object]],
) -> None:
    registry, answered = pending_source

    result = await _evaluate(RESTRICTED)

    assert result == evaluate_metrics.GRAPH_GRANT_REFUSED
    assert "src-g1" not in str(result) and "PENDING" not in str(result)
    assert registry.reads == [] and answered == []


@pytest.mark.asyncio
async def test_an_unrestricted_caller_still_learns_why_the_source_cannot_answer(
    pending_source: tuple[_Registry, list[object]],
) -> None:
    registry, _ = pending_source

    result = await _evaluate(None)

    assert result == {"status": "refused", "code": "graph_source_unusable", "message": PENDING, "answerExecutions": 0}
    assert registry.reads == ["source src-g1"]
