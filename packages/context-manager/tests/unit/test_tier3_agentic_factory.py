# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Agentic Retriever tool-registry factory (``coa_serve.tier3.agentic.factory``)."""

from __future__ import annotations

import ast
import inspect
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
import structlog.testing
from coa_common.guardrail_screener import GuardrailScreener, GuardrailScreenerError, ScreeningResult
from coa_serve import main as serve_main
from coa_serve.clients.base import ConverseResult
from coa_serve.config import ServiceConfig
from coa_serve.tier3.agentic import AgenticBudgetConfig
from coa_serve.tier3.agentic.factory import (
    build_agentic_retriever,
    build_budget_config,
    build_ontology_source,
    build_stop_signal_config,
    build_tool_registry,
)
from coa_serve.tier3.agentic.models import StopReason, StopSignalConfig, SubQuestion
from coa_serve.tier3.agentic.ontology import (
    OntologyFileSource,
    OntologyGraphSource,
)
from coa_serve.tier3.agentic.retriever import AgenticRetriever
from coa_serve.tier3.agentic.tools import ToolRegistry
from coa_serve.tier3.agentic.tools.base import ToolResult
from coa_serve.tier3.graph_traverser import GraphEntity
from coa_serve.tier3.synthesizer import Synthesizer
from coa_serve.tier3.vector_retriever import ChunkResult
from coa_serve.trace import TraceCollector

ONTOLOGY_TOOL = "ontology_lookup"
GRAPH_TOOL = "graph_traversal"
CHUNK_TOOL = "chunk_window"
VECTOR_TOOL = "vector_search"


def make_config(**overrides) -> ServiceConfig:
    """Build a ServiceConfig with safe defaults, overriding fields per test."""
    base = dict(
        guardrail_id="",
        vkg_endpoint="http://vkg.local:8080",
        neptune_endpoint="",
        opensearch_endpoint="",
        bedrock_model_id="model",
        router_model_id="test-router-model",
        bedrock_region="us-east-1",
        data_sources_table="",
        metric_definitions_table="",
        memory_id="",
        session_metadata_table="",
    )
    base.update(overrides)
    return ServiceConfig(**base)


class FakeLLM:
    """Minimal embed/converse client standing in for ``clients.llm``."""

    async def embed(self, text: str) -> list[float]:
        return [0.0, 0.0, 0.0]

    async def converse(self, *args, **kwargs):
        return SimpleNamespace(text="{}", guardrail_blocked=False)


def make_clients() -> SimpleNamespace:
    """A ClientSet-shaped object exposing ``graph`` / ``vector`` / ``llm``."""
    return SimpleNamespace(graph=object(), vector=object(), llm=FakeLLM())


class FakeStepPlanner:
    """A no-op StepPlanner for composing the controller in the assembly test."""

    async def propose_steps(self, *, sub_question, context, tool_specs):
        return []

    async def check_sufficiency(self, *, sub_question, context):
        return False


def _omission_events(logs: list[dict]) -> dict[str, dict]:
    """Index ``agentic_tool_omitted`` warnings by the tool they name."""
    return {
        log["tool"]: log
        for log in logs
        if log.get("event") == "agentic_tool_omitted" and log.get("log_level") == "warning"
    }


@pytest.mark.unit
class TestEndpointGatedOmission:
    def test_unconfigured_endpoints_omit_tools_with_warning(self):
        """No endpoints → only the ontology tool, with a warning per omitted tool."""
        config = make_config(neptune_endpoint="", opensearch_endpoint="")
        clients = make_clients()

        with structlog.testing.capture_logs() as logs:
            registry = build_tool_registry(config, clients)

        # Only the always-on ontology tool survives.
        assert registry.names() == [ONTOLOGY_TOOL]

        # Each omitted tool is named with its missing endpoint(s).
        omissions = _omission_events(logs)
        assert GRAPH_TOOL in omissions
        assert omissions[GRAPH_TOOL]["missing_endpoints"] == ["neptune_endpoint"]
        assert VECTOR_TOOL in omissions
        assert "opensearch_endpoint" in omissions[VECTOR_TOOL]["missing_endpoints"]
        strategy_omission = next(t for t in omissions if t.startswith("strategy:"))
        assert set(omissions[strategy_omission]["missing_endpoints"]) == {
            "neptune_endpoint",
            "opensearch_endpoint",
        }

    def test_graph_tool_present_vector_omitted_when_only_neptune_set(self):
        """Neptune-only → graph tool present, vector + strategy tools omitted."""
        config = make_config(neptune_endpoint="my-neptune:8182", opensearch_endpoint="")
        clients = make_clients()

        with structlog.testing.capture_logs() as logs:
            registry = build_tool_registry(config, clients)

        assert GRAPH_TOOL in registry.names()
        assert VECTOR_TOOL not in registry.names()
        assert ONTOLOGY_TOOL in registry.names()
        # No strategy tools (they need opensearch too).
        assert not [n for n in registry.names() if n.startswith("strategy:")]

        omissions = _omission_events(logs)
        assert VECTOR_TOOL in omissions
        assert "opensearch_endpoint" in omissions[VECTOR_TOOL]["missing_endpoints"]

    def test_vector_omitted_when_embed_client_missing(self):
        """OpenSearch set but no embed client → vector tool omitted, names embed_client."""
        config = make_config(neptune_endpoint="", opensearch_endpoint="my-aoss")
        clients = SimpleNamespace(graph=object(), vector=object(), llm=None)

        with structlog.testing.capture_logs() as logs:
            registry = build_tool_registry(config, clients)

        assert VECTOR_TOOL not in registry.names()
        omissions = _omission_events(logs)
        assert "embed_client" in omissions[VECTOR_TOOL]["missing_endpoints"]

    def test_ontology_tool_always_present(self):
        """The ontology tool is registered regardless of endpoint configuration."""
        for neptune, opensearch in (("", ""), ("n:8182", ""), ("", "aoss")):
            config = make_config(neptune_endpoint=neptune, opensearch_endpoint=opensearch)
            registry = build_tool_registry(config, make_clients())
            assert ONTOLOGY_TOOL in registry.names()


@pytest.mark.unit
class TestFullRegistration:
    def test_all_tools_present_when_endpoints_configured(self):
        """Both store endpoints set → 7 strategy + graph + vector + ontology.

        chunk_window is opt-in via AGENTIC_ENABLE_CHUNK_WINDOW, so it is NOT in the default registry.
        """
        config = make_config(
            neptune_endpoint="my-neptune-host:8182",
            opensearch_endpoint="my-aoss-endpoint",
        )
        clients = make_clients()

        registry = build_tool_registry(config, clients)
        names = registry.names()

        strategy_names = [n for n in names if n.startswith("strategy:")]
        assert len(strategy_names) == 8, names  # 7 traversal + topic_beam
        assert "strategy:topic_beam" in names
        assert GRAPH_TOOL in names
        assert CHUNK_TOOL not in names  # disabled by default (opt-in)
        assert VECTOR_TOOL in names
        assert "search_documents" in names  # breadth-first exhaustive search (same gating as vector_search)
        assert ONTOLOGY_TOOL in names
        # 8 strategy + graph + vector + search_documents + ontology.
        assert len(names) == 12  # nl_to_sql/nl_to_sparql need a StructuredQueryTier (not supplied here)

    def test_chunk_window_registered_when_enabled(self, monkeypatch):
        """AGENTIC_ENABLE_CHUNK_WINDOW=1 + neptune → chunk_window is registered."""
        monkeypatch.setenv("AGENTIC_ENABLE_CHUNK_WINDOW", "1")
        config = make_config(
            neptune_endpoint="my-neptune-host:8182",
            opensearch_endpoint="my-aoss-endpoint",
        )
        registry = build_tool_registry(config, make_clients())
        names = registry.names()
        assert CHUNK_TOOL in names
        # 8 strategy + graph + chunk_window + vector + search_documents + ontology.
        assert len(names) == 13


@pytest.mark.unit
class TestOntologySourceSelection:
    def test_file_source_selected_when_configured(self):
        """``deep_reasoning_ontology_source="file"`` → OntologyFileSource over the file path."""
        config = make_config(deep_reasoning_ontology_source="file", deep_reasoning_ontology_file="/tmp/onto.ttl")
        source = build_ontology_source(config, make_clients())
        assert isinstance(source, OntologyFileSource)

    def test_file_source_is_what_the_registry_wires(self):
        """The registry's ontology tool is backed by the file source when configured."""
        config = make_config(deep_reasoning_ontology_source="file", deep_reasoning_ontology_file="/tmp/onto.ttl")
        registry = build_tool_registry(config, make_clients())
        tool = registry.get(ONTOLOGY_TOOL)
        assert isinstance(tool._source, OntologyFileSource)

    def test_the_graph_source_cache_follows_the_served_version(self):
        """The graph source reads the deployed ontology, so a deploy must invalidate its cache."""
        from coa_serve.served_version import ServedVersionReader

        registry = build_tool_registry(make_config(deep_reasoning_ontology_source="graph"), make_clients())
        assert isinstance(registry.get(ONTOLOGY_TOOL)._served_versions, ServedVersionReader)

    def test_the_graph_source_uses_the_reader_serve_shares(self):
        """One reader for every consumer, so they all see a deploy at the same moment."""
        reader = object()
        registry = build_tool_registry(
            make_config(deep_reasoning_ontology_source="graph"), make_clients(), served_versions=reader
        )
        assert registry.get(ONTOLOGY_TOOL)._served_versions is reader

    def test_the_file_source_cache_does_not(self):
        config = make_config(deep_reasoning_ontology_source="file", deep_reasoning_ontology_file="/tmp/onto.ttl")
        for reader in (None, object()):
            registry = build_tool_registry(config, make_clients(), served_versions=reader)
            assert registry.get(ONTOLOGY_TOOL)._served_versions is None

    def test_graph_source_selected_when_configured(self):
        """``deep_reasoning_ontology_source="graph"`` → OntologyGraphSource over the graph client."""
        config = make_config(deep_reasoning_ontology_source="graph")
        source = build_ontology_source(config, make_clients())
        assert isinstance(source, OntologyGraphSource)

    def test_file_source_without_path_falls_back_to_graph(self):
        """Defense-in-depth: a 'file' source with an empty path would make rdflib
        parse the CWD (IsADirectoryError); the factory falls back to the graph
        source rather than build a source that fails every lookup."""
        config = make_config(deep_reasoning_ontology_source="file", deep_reasoning_ontology_file="")
        source = build_ontology_source(config, make_clients())
        assert isinstance(source, OntologyGraphSource)


@pytest.mark.unit
class TestBudgetConfig:
    def test_budget_built_from_config_fields(self):
        config = make_config(
            deep_reasoning_time_budget_s=45,
            deep_reasoning_max_steps=12,
            deep_reasoning_per_tool_timeout_s=20,
            deep_reasoning_max_fanout=7,
        )
        budget = build_budget_config(config)
        assert budget.time_budget_s == 45.0
        assert budget.max_steps == 12
        assert budget.per_tool_timeout_s == 20.0
        assert budget.max_fanout == 7


@pytest.mark.unit
class TestBuildAgenticRetriever:
    def test_composes_an_agentic_retriever(self, monkeypatch):
        """``build_agentic_retriever`` returns a composed retriever (no endpoints)."""
        monkeypatch.setenv("ENVIRONMENT", "local")
        config = make_config(neptune_endpoint="", opensearch_endpoint="")
        clients = make_clients()

        retriever = build_agentic_retriever(config, clients, FakeStepPlanner())

        assert isinstance(retriever, AgenticRetriever)
        # The composed registry still always carries the ontology tool.
        assert ONTOLOGY_TOOL in retriever._registry.names()

    def test_threads_guardrail_provider_into_synthesizer_and_decomposer(self, monkeypatch):
        """The injected provider must reach BOTH agentic-built consumers and stay live."""
        monkeypatch.setenv("ENVIRONMENT", "local")
        config = make_config(neptune_endpoint="", opensearch_endpoint="", guardrail_id="gr-startup")
        clients = make_clients()

        current = {"gid": "gr-old"}
        retriever = build_agentic_retriever(
            config, clients, FakeStepPlanner(), guardrail_id_provider=lambda: current["gid"]
        )

        # Both agentic-path consumers must read through the provider, not the frozen id.
        assert retriever._synthesizer._effective_guardrail_id() == "gr-old"
        assert retriever._decomposer._effective_guardrail_id() == "gr-old"

        current["gid"] = "gr-new"
        assert retriever._synthesizer._effective_guardrail_id() == "gr-new"
        assert retriever._decomposer._effective_guardrail_id() == "gr-new"

    def test_threads_the_served_version_reader_into_the_ontology_lookup(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "local")
        config = make_config(neptune_endpoint="", opensearch_endpoint="", deep_reasoning_ontology_source="graph")
        reader = object()

        retriever = build_agentic_retriever(config, make_clients(), FakeStepPlanner(), served_versions=reader)

        assert retriever._registry.get(ONTOLOGY_TOOL)._served_versions is reader

    def test_controller_embeds_with_clients_llm_without_an_embed_client(self, monkeypatch):
        """Prod wiring passes no embed_client: the controller still gets the shared embed backend."""
        monkeypatch.setenv("ENVIRONMENT", "local")
        clients = make_clients()

        retriever = build_agentic_retriever(make_config(), clients, FakeStepPlanner())

        assert retriever._controller._embed_fn is clients.llm
        assert retriever._embed_client is clients.llm

    def test_controller_embeds_with_an_explicit_embed_client(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "local")
        embed = FakeLLM()

        retriever = build_agentic_retriever(make_config(), make_clients(), FakeStepPlanner(), embed_client=embed)

        assert retriever._controller._embed_fn is embed
        assert retriever._embed_client is embed

    def test_controller_gets_the_stop_signal_config(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "local")
        config = make_config(
            deep_reasoning_sufficiency_min_confidence=0.7,
            deep_reasoning_progress_similarity_threshold=0.9,
            deep_reasoning_stability_steps=3,
            deep_reasoning_stop_telemetry=True,
        )

        retriever = build_agentic_retriever(config, make_clients(), FakeStepPlanner())

        assert retriever._controller._stop_signals == StopSignalConfig(
            min_confidence=0.7, similarity_threshold=0.9, stability_steps=3, telemetry=True
        )

    def test_planner_built_without_the_stop_signal_config_warns(self, monkeypatch):
        """A planner left at the default config while the controller elicits is logged."""
        from coa_serve.tier3.agentic.planner import BedrockStepPlanner

        monkeypatch.setenv("ENVIRONMENT", "local")
        config = make_config(deep_reasoning_sufficiency_min_confidence=0.7)

        with structlog.testing.capture_logs() as logs:
            build_agentic_retriever(config, make_clients(), BedrockStepPlanner(FakeLLM()))
            build_agentic_retriever(
                config, make_clients(), BedrockStepPlanner(FakeLLM(), stop_signals=build_stop_signal_config(config))
            )

        assert [e["event"] for e in logs].count("deep_reasoning_stop_signal_config_mismatch") == 1


@pytest.mark.unit
class TestStopSignalConfig:
    def test_built_from_config_fields(self):
        config = make_config(
            deep_reasoning_sufficiency_min_confidence=0.6,
            deep_reasoning_progress_similarity_threshold=0.95,
            deep_reasoning_stability_steps=4,
            deep_reasoning_stop_telemetry=True,
        )
        assert build_stop_signal_config(config) == StopSignalConfig(
            min_confidence=0.6, similarity_threshold=0.95, stability_steps=4, telemetry=True
        )

    def test_defaults_are_off(self):
        signals = build_stop_signal_config(make_config())
        assert signals == StopSignalConfig()
        assert signals.elicit is False

    @pytest.mark.parametrize(
        "signals",
        [
            StopSignalConfig(min_confidence=0.5),
            StopSignalConfig(similarity_threshold=0.9),
            StopSignalConfig(telemetry=True),
        ],
    )
    def test_any_signal_elicits(self, signals):
        assert signals.elicit is True

    def test_planner_and_controller_default_to_off(self):
        from coa_serve.tier3.agentic.controller import ReasoningController
        from coa_serve.tier3.agentic.planner import BedrockStepPlanner

        planner = BedrockStepPlanner(FakeLLM())
        assert planner._stop_signals == StopSignalConfig()
        assert ReasoningController(planner)._stop_signals == StopSignalConfig()

    def test_planner_takes_the_config_by_constructor(self):
        from coa_serve.tier3.agentic.planner import BedrockStepPlanner

        signals = StopSignalConfig(min_confidence=0.8)
        assert BedrockStepPlanner(FakeLLM(), stop_signals=signals)._stop_signals is signals


@pytest.mark.unit
class TestLazyImportInvariant:
    def test_importing_factory_does_not_import_graphrag(self):
        """``import ...agentic.factory`` must NOT import ``graphrag_toolkit``.

        Runs in a fresh subprocess (current ``sys.path`` propagated) so a
        ``graphrag_toolkit`` already imported by a sibling test cannot mask a
        regression."""
        code = (
            "import sys; "
            "import coa_serve.tier3.agentic.factory; "
            "leaked = sorted(m for m in sys.modules if m == 'graphrag_toolkit' "
            "or m.startswith('graphrag_toolkit.')); "
            "assert not leaked, leaked; "
            "print('OK')"
        )
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
        assert result.returncode == 0, (
            f"importing factory leaked graphrag_toolkit or failed.\nstdout={result.stdout}\nstderr={result.stderr}"
        )
        assert "OK" in result.stdout


# ── metric_lookup registration ─────────────────────────────────────


@pytest.mark.unit
class TestMetricLookupRegistration:
    @staticmethod
    def _clients(executor):
        return SimpleNamespace(graph=object(), vector=object(), llm=FakeLLM(), query_executor=executor)

    def test_registered_with_resolver_firewall_and_executor(self):
        config = make_config(tier1_metric_timeout_s=35, deep_reasoning_per_tool_timeout_s=20)
        registry = build_tool_registry(config, self._clients(object()), metric_resolver=object(), firewall=object())
        tool = registry.get("metric_lookup")
        assert tool is not None and tool._timeout_seconds == 20  # the smaller of the two timeouts

    @pytest.mark.parametrize("missing", ["metric_resolver", "firewall", "query executor"])
    def test_omitted_when_any_part_is_missing(self, missing):
        kwargs = {"metric_resolver": object(), "firewall": object()}
        executor = None if missing == "query executor" else object()
        kwargs.pop(missing, None)
        with structlog.testing.capture_logs() as logs:
            registry = build_tool_registry(make_config(), self._clients(executor), **kwargs)
        assert registry.get("metric_lookup") is None
        omitted = [log for log in logs if log.get("event") == "agentic_tool_omitted" and log["tool"] == "metric_lookup"]
        assert missing.replace("_", " ") in omitted[0]["reason"]

    def test_main_passes_tier_1s_resolver_and_firewall(self):
        tree = ast.parse(inspect.getsource(serve_main))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "build_agentic_retriever"
        ]
        kwargs = {kw.arg: ast.unparse(kw.value) for kw in calls[0].keywords}
        assert kwargs.get("metric_resolver") == "metric_resolver" and kwargs.get("firewall") == "firewall"


# ── deep-reasoning synthesis screening (retrieval-guardrail wiring) ─


class _RecordingLLM:
    """Records the synthesis prompt and serves the embed backend the composition needs.

    ``build_agentic_retriever`` wires ``clients.llm`` into the synthesizer, the
    decomposer, and the controller's embed function; only the synthesizer's
    ``converse`` is exercised here, and it records the prompt the model received.
    """

    def __init__(self) -> None:
        self.converse = AsyncMock(return_value=ConverseResult(text="Answer. [CONFIDENCE: 0.9]"))

    async def embed(self, text: str) -> list[float]:
        return [0.0, 0.0, 0.0]

    @property
    def last_prompt(self) -> str:
        return self.converse.call_args.kwargs["prompt"]


def _recording_clients() -> SimpleNamespace:
    """A ClientSet-shaped object whose ``llm`` records the synthesis prompt."""
    return SimpleNamespace(graph=object(), vector=object(), llm=_RecordingLLM())


def _screener(blocks, *, error: bool = False) -> MagicMock:
    """A retrieval screener standing in for ``GuardrailScreener``.

    Returns the real :class:`ScreeningResult` the producer returns — ``passed`` is
    the non-exception failure shape (a ``GUARDRAIL_INTERVENED`` block) — or, with
    ``error=True``, raises the producer's own :class:`GuardrailScreenerError`.
    """
    screener = MagicMock(spec=GuardrailScreener)
    if error:
        screener.ascreen_texts = AsyncMock(side_effect=GuardrailScreenerError("unreachable"))
        return screener

    async def _screen(texts: list[str], **_kwargs) -> list[ScreeningResult]:
        results: list[ScreeningResult] = []
        for index, text in enumerate(texts):
            blocked = blocks(text)
            results.append(
                ScreeningResult(
                    text_index=index,
                    passed=not blocked,
                    action="GUARDRAIL_INTERVENED" if blocked else "NONE",
                    intervention_reason="test" if blocked else None,
                )
            )
        return results

    screener.ascreen_texts = AsyncMock(side_effect=_screen)
    return screener


# Single-token chunk texts: datamarking only replaces INTER-word whitespace, so a
# one-word body reaches the prompt verbatim and a substring check is exact.
_BLOCKED = "BLOCKEDINJECTION"
_ALLOWED = "ALLOWEDEVIDENCE"


def _mixed_chunks() -> list[ChunkResult]:
    """One blocked + one allowed chunk — the shared fixture for the screening tests."""
    return [
        ChunkResult(chunk_id="c-bad", text=_BLOCKED, source_doc="bad.pdf", relevance_score=0.9),
        ChunkResult(chunk_id="c-ok", text=_ALLOWED, source_doc="ok.pdf", relevance_score=0.9),
    ]


async def _record_synthesis_prompt(retriever, clients, chunks, entities, *, streaming: bool) -> str:
    """Drive the composed synthesizer (blocking or SSE-streaming) and return its prompt.

    Deep reasoning answers on the SSE endpoint through ``synthesize_stream`` and on
    blocking requests through ``synthesize``; both screen the same way, so a test can
    assert on either from one call site.
    """
    if not streaming:
        await retriever._synthesizer.synthesize("q", chunks, entities)
        return clients.llm.last_prompt
    prompts: list[str] = []

    async def stream(*, prompt, **_kwargs):
        prompts.append(prompt)
        yield "Answer. [CONFIDENCE: 0.9]"

    clients.llm.converse_stream = stream

    async def on_token(_token: str) -> None:
        return None

    await retriever._synthesizer.synthesize_stream("q", chunks, entities, on_token=on_token)
    return prompts[0]


@pytest.mark.unit
class TestDeepReasoningChunkScreening:
    """The deep-reasoning synthesizer gets the standard path's retrieval-guardrail
    screener, so the retrieved document chunks and graph supporting statements that
    reach the synthesis prompt are screened (not only the SQL writer's evidence).
    All tests drive the real :class:`Synthesizer` that ``build_agentic_retriever``
    composes, proving the wiring rather than a construction detail."""

    @staticmethod
    def _build(monkeypatch, *, chunk_screener):
        monkeypatch.setenv("ENVIRONMENT", "local")
        clients = _recording_clients()
        retriever = build_agentic_retriever(make_config(), clients, FakeStepPlanner(), chunk_screener=chunk_screener)
        return retriever, clients

    async def test_blocked_chunk_absent_allowed_present_and_logged(self, monkeypatch):
        """A blocked chunk never reaches the deep-reasoning prompt; the allowed one
        does, and the standard path's exclusion log event is emitted."""
        screener = _screener(lambda text: _BLOCKED in text)
        retriever, clients = self._build(monkeypatch, chunk_screener=screener)
        chunks = _mixed_chunks()

        with structlog.testing.capture_logs() as logs:
            await retriever._synthesizer.synthesize("q", chunks, [])

        prompt = clients.llm.last_prompt
        assert _ALLOWED in prompt
        assert _BLOCKED not in prompt
        excluded = next(e for e in logs if e["event"] == "chunks_excluded_by_screening")
        assert excluded["excluded"] == 1

    async def test_the_streaming_answer_is_screened_too(self, monkeypatch):
        """Deep reasoning streams its answer on the SSE endpoint; that path screens the same way."""
        screener = _screener(lambda text: _BLOCKED in text)
        retriever, clients = self._build(monkeypatch, chunk_screener=screener)
        prompts: list[str] = []

        async def stream(*, prompt, **_kwargs):
            prompts.append(prompt)
            yield "Answer. [CONFIDENCE: 0.9]"

        clients.llm.converse_stream = stream
        chunks = _mixed_chunks()

        async def on_token(_token: str) -> None:
            return None

        await retriever._synthesizer.synthesize_stream("q", chunks, [], on_token=on_token)
        assert prompts and _ALLOWED in prompts[0] and _BLOCKED not in prompts[0]

    @pytest.mark.parametrize("streaming", [False, True])
    async def test_blocked_graph_statement_absent_from_deep_reasoning_prompt(self, monkeypatch, streaming):
        """Graph supporting statements are document-derived text, so the composed
        synthesizer screens them on BOTH the blocking and the SSE streaming path:
        a blocked statement is withheld, a clean one on the same entity is kept.
        Deep reasoning answers on the SSE endpoint through the streaming path, so if
        ``synthesize_stream`` stopped screening entity statements this would fail."""
        screener = _screener(lambda text: _BLOCKED in text)
        retriever, clients = self._build(monkeypatch, chunk_screener=screener)
        entity = GraphEntity(
            uri="urn:acme",
            label="Acme",
            type="Company",
            relationships=(),
            properties={"supportingStatements": f'["{_ALLOWED}", "{_BLOCKED}"]'},
        )

        with structlog.testing.capture_logs() as logs:
            prompt = await _record_synthesis_prompt(retriever, clients, [], [entity], streaming=streaming)

        assert _ALLOWED in prompt
        assert _BLOCKED not in prompt
        assert any(e["event"] == "graph_statements_excluded_by_screening_or_bound" for e in logs)

    async def test_screener_error_fails_open_chunk_reaches_prompt(self, monkeypatch):
        """A ``GuardrailScreenerError`` is fail-open for chunks (an unreachable
        guardrail must not empty every answer), as on the standard path."""
        retriever, clients = self._build(monkeypatch, chunk_screener=_screener(None, error=True))
        chunk = ChunkResult(chunk_id="c", text=_BLOCKED, source_doc="d.pdf", relevance_score=0.9)

        await retriever._synthesizer.synthesize("q", [chunk], [])

        assert _BLOCKED in clients.llm.last_prompt

    async def test_no_screener_leaves_context_unscreened(self, monkeypatch):
        """With no retrieval guardrail configured (``None``), behaviour is unchanged:
        the screener is absent and every chunk reaches the prompt, no exclusion."""
        retriever, clients = self._build(monkeypatch, chunk_screener=None)
        assert retriever._synthesizer._chunk_screener is None
        chunks = _mixed_chunks()

        with structlog.testing.capture_logs() as logs:
            await retriever._synthesizer.synthesize("q", chunks, [])

        prompt = clients.llm.last_prompt
        assert _BLOCKED in prompt
        assert _ALLOWED in prompt
        assert not [e for e in logs if e["event"] == "chunks_excluded_by_screening"]

    def test_factory_wires_the_screener_into_the_synthesizer(self, monkeypatch):
        """Guards the seam directly: the exact screener passed to the factory is the
        one the composed synthesizer holds."""
        screener = _screener(lambda text: False)
        retriever, _ = self._build(monkeypatch, chunk_screener=screener)
        assert retriever._synthesizer._chunk_screener is screener


# ── deep-reasoning screening through the PUBLIC AgenticRetriever entry point ─


class _StopController:
    """A controller whose loop gathers nothing and stops at once, so ``resolve``
    reaches synthesis over exactly the final-search context the test injected."""

    async def run_one_loop(self, sub_question, ctx, registry, clock, queue, trace, *, namespace, **_):
        return StopReason.queue_drained


class _OneSubQuestionDecomposer:
    """A decomposer returning the query as a single sub-question (no LLM call)."""

    async def decompose(self, query, trace=None):
        return [SubQuestion(text=query)]


class _FinalSearchTool:
    """The guaranteed final-semantic-search tool, returning a fixed chunk/entity set."""

    name = "strategy:chunk_based_semantic"
    description = "fake final semantic search"
    input_schema = {"query": "str"}  # noqa: RUF012 - test double, not a mutable shared default
    output_schema: dict = {}  # noqa: RUF012 - test double

    def __init__(self, chunks, entities) -> None:
        self._chunks = tuple(chunks)
        self._entities = tuple(entities)

    async def invoke(self, *, namespace, **_kwargs):
        return ToolResult(chunks=self._chunks, entities=self._entities)


@pytest.mark.unit
class TestDeepReasoningScreeningThroughPublicEntry:
    """Drive the PUBLIC ``AgenticRetriever.resolve`` end to end, not the synthesizer
    seam: a chunk (and a graph statement) the retrieval guardrail blocks must be
    absent from the answer prompt AND from ``supportingContent`` AND from
    ``graphContext``. A refactor that built the final prompt elsewhere, or returned
    the pre-screening context as citations, fails here even with the seam intact."""

    @staticmethod
    def _retriever(monkeypatch, *, chunk_screener, chunks, entities):
        monkeypatch.setenv("ENVIRONMENT", "local")
        clients = _recording_clients()
        synthesizer = Synthesizer(clients.llm, "", chunk_screener=chunk_screener, max_prompt_chunks=None)
        registry = ToolRegistry()
        registry.register(_FinalSearchTool(chunks, entities))
        retriever = AgenticRetriever(
            registry,
            _StopController(),
            _OneSubQuestionDecomposer(),
            synthesizer,
            AgenticBudgetConfig(),
            final_semantic_search=True,
            chunk_screener=chunk_screener,
        )
        return retriever, clients

    async def test_blocked_chunk_and_statement_absent_from_prompt_and_result(self, monkeypatch):
        screener = _screener(lambda text: _BLOCKED in text)
        entity = GraphEntity(
            uri="urn:acme",
            label="Acme",
            type="Company",
            relationships=(),
            properties={"supportingStatements": f'["{_ALLOWED}", "{_BLOCKED}"]'},
        )
        retriever, clients = self._retriever(
            monkeypatch, chunk_screener=screener, chunks=_mixed_chunks(), entities=[entity]
        )

        result = await retriever.resolve("q", "acme", trace=TraceCollector())

        # 1. Out of the synthesis prompt.
        prompt = clients.llm.last_prompt
        assert _ALLOWED in prompt
        assert _BLOCKED not in prompt
        # 2. Out of supportingContent — the blocked chunk is not returned as a citation.
        assert {c["chunkId"] for c in result.supporting_content} == {"c-ok"}
        assert _BLOCKED not in " ".join(c["text"] for c in result.supporting_content)
        # 3. Out of graphContext — the blocked supporting statement is gone, the
        # clean one on the same entity stays.
        graph_blob = str(result.graph_context)
        assert _ALLOWED in graph_blob
        assert _BLOCKED not in graph_blob

    async def test_no_screener_returns_everything_through_the_public_entry(self, monkeypatch):
        """Control: with no retrieval guardrail the same run returns the blocked
        text, proving the screener — not some other filter — removed it above."""
        retriever, clients = self._retriever(monkeypatch, chunk_screener=None, chunks=_mixed_chunks(), entities=[])

        result = await retriever.resolve("q", "acme", trace=TraceCollector())

        assert _BLOCKED in clients.llm.last_prompt
        assert {c["chunkId"] for c in result.supporting_content} == {"c-bad", "c-ok"}
