# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 3 gives no hidden metric's name to its synthesis prompt, for a caller whose grant declares allowedMetrics.

Tier 3 traverses the namespace's graphs (from seed URIs, or by keyword) and seeds that traverse from the ontology
vector index. For a caller whose grant declares ``allowedMetrics`` it traverses without the governed-metrics graph
and drops seeds that are governed metrics, as the traverse route does for the same caller. A caller without such a
grant runs exactly as before: the same calls, the same query text.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from coa_common.constants import URN_PREFIX
from coa_serve.tier3.graph_traverser import GraphTraverser
from coa_serve.tier3.knowledge_retriever import KnowledgeRetriever, Tier3Result
from coa_serve.tier3.synthesizer import SynthesisResult
from coa_serve.trace import TraceCollector

from .test_graph_traverse_hides_governed_metrics import NS, TEMPLATE, _LocalGraph, _names
from .test_orchestrator import _base_vector_hit, _make_orchestrator

pytestmark = pytest.mark.unit

GOVERNED_METRIC = f"urn:{URN_PREFIX}:{NS}:metric:secret_margin"


async def test_a_restricted_keyword_traverse_names_no_governed_metric() -> None:
    graph = _LocalGraph()
    traverser = GraphTraverser(graph, graph_uri_template=TEMPLATE)
    shown = await traverser.traverse("secret_margin", NS, entities=["secret_margin"])
    hidden = await traverser.traverse("secret_margin", NS, entities=["secret_margin"], hide_governed=True)
    assert "secret_margin" in _names(shown)
    assert "secret_margin" not in _names(hidden)
    await traverser.traverse("secret_margin", NS, entities=["secret_margin"], hide_governed=False)
    assert graph.queries[0] == graph.queries[2]


def _retriever() -> tuple[KnowledgeRetriever, AsyncMock]:
    graph = AsyncMock()
    graph.traverse.return_value = []
    graph.traverse_from_uris.return_value = []
    synthesizer = AsyncMock()
    synthesizer.synthesize.return_value = SynthesisResult(answer="answer", confidence=0.5, duration_ms=1)
    return KnowledgeRetriever(None, graph, synthesizer), graph


@pytest.mark.parametrize("uris", [None, ["https://example.test/schema/Customer"]], ids=["keyword", "from-uris"])
async def test_the_retriever_passes_the_mark_to_either_traverse(uris: list[str] | None) -> None:
    retriever, graph = _retriever()
    await retriever.resolve("customers", NS, entity_uris=uris, hide_governed=True)
    called = graph.traverse_from_uris if uris else graph.traverse
    assert called.await_args.kwargs.get("hide_governed") is True


@pytest.mark.parametrize("uris", [None, ["https://example.test/schema/Customer"]], ids=["keyword", "from-uris"])
async def test_without_the_mark_the_traverse_calls_are_unchanged(uris: list[str] | None) -> None:
    retriever, graph = _retriever()
    await retriever.resolve("customers", NS, entity_uris=uris)
    called = graph.traverse_from_uris if uris else graph.traverse
    assert "hide_governed" not in called.await_args.kwargs


def _seeding_orchestrator() -> object:
    vector_client = AsyncMock()
    vector_client.search.return_value = [
        _base_vector_hit("class", "https://example.test/schema/Customer"),
        _base_vector_hit("class", GOVERNED_METRIC, hit_id="h2"),
    ]
    return _make_orchestrator(vector_client=vector_client, oss_ontology_index="scl-onto")


async def test_a_restricted_seed_search_drops_governed_metrics() -> None:
    orch = _seeding_orchestrator()
    assert await orch._resolve_seed_uris([0.1] * 10, NS) == ["https://example.test/schema/Customer", GOVERNED_METRIC]
    assert await orch._resolve_seed_uris([0.1] * 10, NS, hide_governed=True) == ["https://example.test/schema/Customer"]


@pytest.mark.parametrize(
    ("profile", "hide"),
    [
        ({"allowedMetrics": ["revenue"]}, True),
        ({"allowedMetrics": []}, True),
        ({"userId": "ana"}, False),
        (None, False),
    ],
    ids=["a-list", "an-empty-list", "no-list", "no-profile"],
)
async def test_tier3_hides_the_governed_graph_from_a_caller_with_an_allowed_metrics_list(
    profile: dict | None, hide: bool
) -> None:
    orch = _seeding_orchestrator()
    orch._knowledge_retriever = AsyncMock()
    orch._knowledge_retriever.lexical_enabled = False
    orch._knowledge_retriever.resolve.return_value = Tier3Result(
        synthesized_answer="stub", supporting_content=(), graph_context=(), confidence=0.5
    )
    await orch._run_tier3("customers", NS, TraceCollector(), profile=profile, seed_embedding=[0.1] * 10)
    kwargs = orch._knowledge_retriever.resolve.await_args.kwargs
    assert kwargs.get("hide_governed", False) is hide
    assert ("hide_governed" in kwargs) is hide  # an unrestricted caller's call is exactly as before
    assert (GOVERNED_METRIC in (kwargs["entity_uris"] or [])) is not hide
