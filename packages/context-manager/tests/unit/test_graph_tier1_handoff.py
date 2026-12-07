# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A graph Tier 1 decline that recognized a segment forwards its SPARQL definition.

The graph ``DeclinedMetricContext`` renders the recognised segments as an authoritative block. The native SPARQL
strategy (``nl_to_sparql``) passes it to its translator, which places it in the prompt the way NL→SQL places a
governed SQL formula; NL→SQL itself forwards no graph block, since a SPARQL pattern is not a SQL formula.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from coa_common.constants import StructuredBackend
from coa_serve import structured_request
from coa_serve.clients.base import ConverseResult
from coa_serve.clients.sources_registry import SourceComposition
from coa_serve.clients.sparql_clients import SparqlClientCache
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import Orchestrator
from coa_serve.tier1.graph.binder import bind
from coa_serve.tier1.graph.catalog import GraphCatalogReader, parse_catalog
from coa_serve.tier1.graph.labels import GraphLabelReader, LabelIndex
from coa_serve.tier1.graph.route import GraphTier1, decline_context
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier1.metric_types import DeclinedMetricContext
from coa_serve.tier2.nl_to_sql.strategy import _governed_metric_block
from coa_serve.tier2.ontop.nl_to_sparql import TranslationResult
from coa_serve.tier2.ontop.sparql_validator import ValidationResult
from coa_serve.tier2.ontop.tbox_context import TBoxContext
from coa_serve.tier2.sparql.nl_to_sparql import NativeNLtoSPARQL
from coa_serve.tier2.sparql.strategy import SparqlStrategy
from coa_serve.tier2.strategy import StrategyContext, StructuredQueryTier
from coa_serve.tier3.knowledge_retriever import Tier3Result
from coa_serve.trace import TraceCollector

from .graph_tier1_fakes import (
    API,
    CATALOG_BODY,
    NAMESPACE,
    SCHEMA,
    TOKEN,
    FakeEndpoint,
    Route,
    client_cache,
    demo_rows,
    graph_source,
    registry,
)

pytestmark = pytest.mark.unit

TIKTOK = "How many households have a TikTok app affinity above 0.8?"
APP_PATTERN = f"?member <{SCHEMA}appAffinity> ?a ."
HEADER = "## Governed graph segments (first-party, authoritative)"
FRAGMENT = DeclinedMetricContext(
    metric_id="m1",
    metric_name="app_affinity",
    sql_template="app_affinity: SELECT ... FROM app_scores",
    unhandled_qualifier="unrecognised term 'tiktok'",
    match_source="fragment",
)


def _graph_decline() -> DeclinedMetricContext:
    catalog = parse_catalog(CATALOG_BODY)
    context = decline_context(
        bind(TIKTOK, catalog, LabelIndex.from_rows(catalog.segments, demo_rows(catalog.segments)))
    )
    assert context is not None
    return context


class TestPromptBlock:
    def test_a_fragment_decline_keeps_the_user_text_out_of_authoritative_context(self):
        assert "tiktok" not in FRAGMENT.prompt_block.lower()
        assert "Why Tier 1 declined" not in FRAGMENT.prompt_block
        assert FRAGMENT.sql_template in FRAGMENT.prompt_block

    def test_a_graph_decline_renders_its_segments_sparql_as_authoritative_context(self):
        block = _graph_decline().prompt_block
        assert block.startswith("GOVERNED GRAPH SEGMENT DEFINITIONS (authored, authoritative).")
        assert "Segment appAffinity (selects household members):" in block
        assert APP_PATTERN in block and "FILTER (?score > ?minScore)" in block
        assert "minScore, number, compared with >, from 0 to 1, default 0.5" in block
        assert "tiktok" not in block.lower()  # the decline reason quotes the question: it is not prompt text
        assert "tables" not in block and "SQL" not in block

    def test_a_graph_decline_with_no_definitions_forwards_nothing(self):
        empty = DeclinedMetricContext(
            metric_id="", metric_name="", sql_template=" ", unhandled_qualifier="x", match_source="graph"
        )
        assert empty.prompt_block == ""

    def test_nl_to_sql_forwards_no_graph_block(self):
        assert _governed_metric_block(_graph_decline(), "") == ""
        assert _governed_metric_block(FRAGMENT, "") == FRAGMENT.prompt_block != ""


class _Translator:
    def __init__(self) -> None:
        self.translate = AsyncMock(
            return_value=TranslationResult(
                sparql=None,
                confidence=0.0,
                valid=False,
                tbox_context=TBoxContext(classes=[{"uri": "x"}], properties=[]),
            )
        )


def _strategy(translator: _Translator) -> SparqlStrategy:
    reg = MagicMock()
    reg.find_sole_graph_source = AsyncMock(return_value=graph_source())
    return SparqlStrategy(
        translator=translator, sources_registry=reg, client_cache=SparqlClientCache(factory=MagicMock())
    )


class TestSparqlStrategy:
    @pytest.mark.parametrize(
        ("declined", "forwarded"),
        [("graph", True), ("fragment", False), (None, False)],
        ids=["graph-decline", "sql-fragment-decline", "no-decline"],
    )
    async def test_the_strategy_forwards_only_a_graph_decline_to_its_translator(self, declined, forwarded):
        context_metric = {"graph": _graph_decline(), "fragment": FRAGMENT, None: None}[declined]
        translator = _Translator()
        context = StrategyContext(trace=TraceCollector(), declined_metric=context_metric)
        await _strategy(translator).resolve(TIKTOK, NAMESPACE, context)
        governed = translator.translate.await_args.kwargs["governed_metric"]
        assert governed == (context_metric.prompt_block if forwarded else "")


def _wired_translator(llm: AsyncMock) -> NativeNLtoSPARQL:
    translator = NativeNLtoSPARQL(AsyncMock(), llm)
    builder = MagicMock()
    builder.build = AsyncMock(return_value=TBoxContext(classes=[{"uri": SCHEMA + "Household"}], properties=[]))
    builder.format_for_prompt = MagicMock(return_value="schema")
    translator._tbox_builder = builder
    translator._validator = MagicMock(validate=AsyncMock(return_value=ValidationResult(valid=True)))
    return translator


def _llm() -> AsyncMock:
    llm = AsyncMock()
    llm.converse.return_value = ConverseResult(text="```sparql\nSELECT ?m WHERE { ?m a <x> }\n```\nConfidence: 0.8\n")
    return llm


class TestTranslatorPrompt:
    async def test_the_block_precedes_the_instruction_as_first_party_context(self):
        llm, block = _llm(), _graph_decline().prompt_block
        await _wired_translator(llm).translate(TIKTOK, NAMESPACE, governed_metric=block)
        prompt = llm.converse.call_args.kwargs["prompt"]
        assert f"{HEADER}\n{block}" in prompt
        assert prompt.index(HEADER) < prompt.index("Generate a SPARQL query for the user question.")
        assert llm.converse.call_args.kwargs["guard_content"] == TIKTOK

    async def test_no_part_of_the_question_reaches_the_prompt_text(self):
        """The question reaches the model only as guardContent; a decline reason that quotes it stays out."""
        llm, decline = _llm(), _graph_decline()
        assert "tiktok" in decline.unhandled_qualifier
        await _wired_translator(llm).translate(TIKTOK, NAMESPACE, governed_metric=decline.prompt_block)
        assert "tiktok" not in llm.converse.call_args.kwargs["prompt"].lower()
        assert llm.converse.call_args.kwargs["guard_content"] == TIKTOK

    async def test_without_a_block_the_prompt_is_unchanged(self):
        with_empty, without = _llm(), _llm()
        await _wired_translator(with_empty).translate(TIKTOK, NAMESPACE, governed_metric="")
        await _wired_translator(without).translate(TIKTOK, NAMESPACE)
        assert with_empty.converse.call_args.kwargs["prompt"] == without.converse.call_args.kwargs["prompt"]
        assert HEADER not in without.converse.call_args.kwargs["prompt"]


async def test_a_typed_graph_decline_reaches_the_sparql_strategys_translator_through_the_orchestrator():
    route = Route()
    client = structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(route))
    graph = GraphTier1(
        client, GraphCatalogReader(client), GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint()))
    )
    translator = _Translator()
    composition = MagicMock()
    composition.get_source_composition = AsyncMock(
        return_value=SourceComposition(
            has_structured_source=True,
            has_unstructured_source=False,
            structured_backends=frozenset({StructuredBackend.RDF_SPARQL}),
        )
    )
    metric_resolver = MagicMock(match=AsyncMock(return_value=MetricMatch(found=False)), list_all=MagicMock())
    knowledge = AsyncMock(lexical_enabled=False)
    knowledge.resolve.return_value = Tier3Result(
        synthesized_answer="t3", supporting_content=(), graph_context=(), confidence=0.5
    )
    orch = Orchestrator(
        metric_resolver=metric_resolver,
        knowledge_retriever=knowledge,
        structured_query_tier=StructuredQueryTier(strategies=[_strategy(translator)]),
        sources_registry=composition,
        graph_tier1=graph,
    )
    await orch.resolve(InvokeRequest(query=TIKTOK, namespace=NAMESPACE), authorization=TOKEN)
    governed = translator.translate.await_args.kwargs["governed_metric"]
    assert APP_PATTERN in governed and "appAffinityAtLeast" in governed
    assert not [r for r in route.requests if r.method == "POST"]
    metric_resolver.match.assert_not_called()
