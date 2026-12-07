# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 3 orchestrator -- parallel retrieval + single-shot LLM synthesis.

Runs document k-NN search and Neptune graph traversal in parallel (partial failure
tolerant), or delegates retrieval to the lexical retriever when one is configured.
Precomputed structured data and the catalog summary are passed in. After
retrieval, assembles all context and makes one LLM Converse call.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

import structlog

if TYPE_CHECKING:
    from ..lexical.baseline_retriever import BaselineLexicalRetriever
    from ..lexical.strategies import RetrieverStrategy

from ..run_scope import SOURCE_INVENTORY_UNAVAILABLE, SOURCE_INVENTORY_UNAVAILABLE_DETAIL
from ..step_ids import StepId
from ..trace import TraceCollector, client_error_detail
from .graph_traverser import GraphTraverser
from .synthesizer import SynthesisResult, Synthesizer
from .vector_retriever import VectorRetriever

logger = structlog.get_logger(__name__)

T = TypeVar("T")

# Per-source retrieval timeouts (configurable via environment).
# TIER3_PER_SOURCE_TIMEOUT_S is a single-knob default for both sources; the
# per-source vars override it. Malformed values fall back rather than crashing
# service startup.


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


_PER_SOURCE_TIMEOUT_S = _float_env("TIER3_PER_SOURCE_TIMEOUT_S", 10.0)
VECTOR_SEARCH_TIMEOUT_S = _float_env("TIER3_VECTOR_TIMEOUT", _PER_SOURCE_TIMEOUT_S)
# Passages a "list every X" question reads on the standard path (the retriever caps it
# at its own maximum); the synthesis then keeps one per document.
# Configured through ``TIER3_EXHAUSTIVE_TOP_K`` (config.py); this is the default.
EXHAUSTIVE_TOP_K = 50
GRAPH_TRAVERSE_TIMEOUT_S = _float_env("TIER3_GRAPH_TIMEOUT", _PER_SOURCE_TIMEOUT_S)
# Bound on the follow-up language detection (one short model call). The language
# is advisory: when it does not arrive in time, synthesis uses the generic
# "match the question's language" directive instead of waiting. The call runs
# alongside retrieval, whose per-source bound is 10 s by default, so the same
# bound here rarely adds to the request's latency.
ANSWER_LANGUAGE_TIMEOUT_S = 10.0


OnTokenCallback = Callable[[str], Awaitable[None]]


# Deprecated wire aliases for one release. `sourceDoc` and `label` were never in
# the Smithy `SupportingContent` shape but they WERE on the wire, and the deployed
# web app reads `item.sourceDoc ?? item.label ?? "Unknown source"`. Removing them
# in the same change that renames them would make every citation in an
# already-deployed UI render "Unknown source" the moment this service ships, with
# no error and no alarm. Emitting both spellings removes that ordering constraint
# for `supportingContent` only. It does not cover `graphContext`: the previous web
# app renders the new top-level `relationships` list as blank arrow rows, so the web
# app still has to ship before this service, or together with it. Delete this block
# (and the note in external-docs/content/serve.md) one release after the web app
# ships.
_EMIT_DEPRECATED_SUPPORTING_CONTENT_ALIASES = True


def _supporting_content_from_chunk(chunk: Any, *, include_deprecated_aliases: bool = True) -> dict[str, Any]:
    """Map a retrieved chunk to the Smithy ``SupportingContent`` wire shape.

    ``source_doc`` is the opaque document identity populated by the retrieval
    layer; ``source_doc_name`` is the separate, human-readable original file
    name. Keeping the mapper shared prevents the hand-rolled, lexical, and
    agentic Tier-3 paths from drifting onto legacy ``sourceDoc`` / ``label``
    fields again.

    The legacy ``sourceDoc`` / ``label`` keys are still emitted as DEPRECATED
    ALIASES carrying exactly their previous values, so a consumer deployed before
    this change keeps rendering citations. See
    :data:`_EMIT_DEPRECATED_SUPPORTING_CONTENT_ALIASES`. Only Tier-3
    ``supportingContent`` ever sent them; ``KBSearch`` passes
    ``include_deprecated_aliases=False`` because its chunks never carried them.
    """
    source_document_name = getattr(chunk, "source_doc_name", "")
    if not isinstance(source_document_name, str):
        source_document_name = ""

    supporting_content = {
        "chunkId": chunk.chunk_id,
        "text": chunk.text,
        "sourceDocumentId": chunk.source_doc,
        "relevanceScore": chunk.relevance_score,
    }
    if source_document_name.strip():
        supporting_content["sourceDocumentName"] = source_document_name
    if include_deprecated_aliases and _EMIT_DEPRECATED_SUPPORTING_CONTENT_ALIASES:
        legacy_label = getattr(chunk, "label", "")
        supporting_content["sourceDoc"] = chunk.source_doc
        supporting_content["label"] = legacy_label if isinstance(legacy_label, str) else ""
    return supporting_content


def _has_document_provenance(chunk: Any) -> bool:
    """Whether a chunk can be exposed as source-document supporting content."""
    source_document_id = getattr(chunk, "source_doc", "")
    return isinstance(source_document_id, str) and bool(source_document_id.strip())


def _is_valid_document_chunk(chunk: Any) -> bool:
    """Whether a chunk is safe to synthesize and expose as document evidence."""
    chunk_id = getattr(chunk, "chunk_id", "")
    text = getattr(chunk, "text", "")
    return (
        _has_document_provenance(chunk)
        and isinstance(chunk_id, str)
        and bool(chunk_id.strip())
        and isinstance(text, str)
        and bool(text.strip())
    )


def _validated_document_chunks(chunks: Any) -> tuple[list[Any], int]:
    """Keep the valid document chunks of a vector result and count every drop.

    The count includes chunks the retriever already rejected while mapping hits
    (``ChunkSearchResults.dropped_anonymous_chunks``) plus any rejected here, so
    each caller reports the same total instead of dropping evidence silently.
    """
    mapped_drop_count = int(getattr(chunks, "dropped_anonymous_chunks", 0) or 0)
    valid_chunks = [chunk for chunk in chunks if _is_valid_document_chunk(chunk)]
    return valid_chunks, mapped_drop_count + len(chunks) - len(valid_chunks)


def _mark_dropped_document_chunks(trace_steps: list[dict], step: str, dropped_count: int) -> None:
    """Mark one retrieval trace as degraded after provenance validation."""
    if dropped_count <= 0:
        return
    suffix = f"dropped {dropped_count} anonymous or malformed document chunks"
    for index in range(len(trace_steps) - 1, -1, -1):
        trace_step = trace_steps[index]
        if trace_step.get("step") != step:
            continue
        detail = str(trace_step.get("detail") or "")
        trace_steps[index] = {
            **trace_step,
            "status": "degraded",
            "detail": detail if suffix in detail else "; ".join(part for part in (detail, suffix) if part),
        }
        return
    trace_steps.append(
        {
            "step": step,
            "status": "degraded",
            "durationMs": 0,
            "detail": suffix,
        }
    )


@dataclass(frozen=True)
class Tier3Result:
    """Result of Tier 3 retrieval + synthesis: the answer plus supporting context."""

    synthesized_answer: str
    supporting_content: tuple[dict, ...]
    graph_context: tuple[dict, ...]
    confidence: float
    supporting_content_truncated: bool = False
    guardrail_blocked: bool = False
    trace_steps: tuple[dict, ...] = ()
    degraded_sources: tuple[dict, ...] = ()
    # Best-effort/partial signal. The hand-rolled and lexical-baseline paths
    # leave this at the default (False) and derive partiality from
    # ``degraded_sources`` at assembly time; the agentic path sets it on
    # time-budget-expiry / all-tools-fail / no-context paths.
    partial: bool = False
    # Query artifacts the agentic path built + executed to reach its answer.
    # ``query_used`` is the SQL, ``sparql_generated`` the SPARQL — same
    # two fields Standard mode surfaces. When multiple structured statements ran,
    # these carry the LAST of each kind (the query that produced the final
    # numbers, matching Standard's single-query semantics). The hand-rolled and
    # lexical paths leave both None. Surfaced on the QueryResult only when the
    # caller opts in via ``options.includeDebugInfo`` — see the assembler.
    query_used: str | None = None
    sparql_generated: str | None = None
    # The synthesizer emitted its "could not answer from the context" marker: none of
    # the retrieved passages addressed the question (distinct from a guardrail block and
    # from a partial answer). The orchestrator's single-tier knowledge path treats this
    # like "found nothing" and gives the question one deep-reasoning attempt.
    could_not_answer: bool = False
    # The synthesizer emitted its [INSUFFICIENT_CONTEXT] marker: some retrieved passages
    # were relevant but did not contain the fact the question asked for, so the answer
    # hedged. The orchestrator's single-tier knowledge path escalates it to one
    # deep-reasoning attempt, the same as ``could_not_answer``. A correct
    # bounded answer does not set it.
    insufficient_context: bool = False


class KnowledgeRetriever:
    """Tier 3 orchestrator -- parallel retrieval + LLM synthesis."""

    def __init__(
        self,
        vector_retriever: VectorRetriever | None,
        graph_traverser: GraphTraverser | None,
        synthesizer: Synthesizer,
        lexical_retriever: BaselineLexicalRetriever | None = None,
        exhaustive_top_k: int = EXHAUSTIVE_TOP_K,
    ):
        """Wire the retrieval sources and synthesizer for Tier 3.

        Args:
            vector_retriever: Optional k-NN chunk retriever.
            graph_traverser: Optional Neptune graph traverser.
            synthesizer: LLM synthesizer that composes the final answer.
            lexical_retriever: Optional graphrag lexical baseline retriever.
            exhaustive_top_k: Passages an enumeration reads (``TIER3_EXHAUSTIVE_TOP_K``).
        """
        self._exhaustive_top_k = exhaustive_top_k
        self._vector = vector_retriever
        self._graph = graph_traverser
        self._synthesizer = synthesizer
        self._lexical = lexical_retriever

    @property
    def vector_retriever(self) -> VectorRetriever | None:
        """Public access to vector retriever for T-Box context assembly."""
        return self._vector

    @property
    def lexical_enabled(self) -> bool:
        """True when a lexical baseline retriever is configured.

        Lets the orchestrator decide whether to resolve a retriever strategy
        without importing the strategy registry (which eagerly pulls in
        graphrag_toolkit) on the default hand-rolled path.
        """
        return self._lexical is not None

    def set_lexical_retriever(self, lexical_retriever: BaselineLexicalRetriever | None) -> None:
        """Set the lexical baseline retriever, which ``main`` builds for the query path after the rest of serve."""
        self._lexical = lexical_retriever

    async def resolve(
        self,
        query: str,
        namespace: str,
        *,
        embedding: list[float] | None = None,
        entity_uris: list[str] | None = None,
        tier2_sparql_hint: str | None = None,
        catalog_summary: list[dict[str, Any]] | None = None,
        structured_data: list[dict[str, Any]] | None = None,
        conversation_history: list[dict[str, str]] | None = None,
        on_token: OnTokenCallback | None = None,
        trace: TraceCollector | None = None,
        retriever_strategy: RetrieverStrategy | None = None,
        model_id: str | None = None,
        hide_governed: bool = False,
        exhaustive: bool = False,
    ) -> Tier3Result:
        """Run parallel retrieval and synthesize a response.

        Args:
            query: Natural language query.
            namespace: Namespace scope.
            embedding: Pre-computed query embedding from routing (avoids re-embedding).
            entity_uris: Entity URIs from routing vector hits for graph traversal.
            tier2_sparql_hint: Failed Tier 2 SPARQL for VKG context retrieval.
            catalog_summary: Metric definitions from MetricResolver.list_all().
            structured_data: Any partial structured data from upstream.
            conversation_history: Prior conversation turns.
            on_token: Callback for streaming tokens during synthesis.
            trace: TraceCollector for progressive step emission.
            retriever_strategy: Resolved lexical retriever strategy for this
                request. Used only when a lexical retriever is configured;
                ignored entirely on the hand-rolled path.
            model_id: Optional per-call LLM model override for synthesis.
            hide_governed: For a caller whose grant declares ``allowedMetrics``: traverse without the
                governed-metrics graph, so no hidden metric's name reaches the synthesis prompt.
            exhaustive: A "list every X" question: the vector search reads up to
                ``EXHAUSTIVE_TOP_K`` passages and the synthesis keeps one per document
                (the synthesizer's per-document window), so the answer can cover the set.

        Returns:
            Tier3Result with synthesized answer, supporting content, and trace.
        """
        if trace is None:
            trace = TraceCollector()
        trace_steps: list[dict] = []

        # Delegate to the graphrag lexical retriever only when a strategy was
        # resolved for this request (a per-request options.retrieverStrategy, or
        # a deployment default under TIER3_STRATEGY=lexical-baseline). When no
        # strategy is resolved (the default hand-rolled path, or lexical-baseline
        # absent a request value with no deployment default), fall through to the
        # parallel vector + graph retrieval below. The retriever is built on every
        # deployment, so the strategy — not its mere presence — is the trigger.
        if self._lexical is not None and retriever_strategy is not None:
            return await self._resolve_via_lexical(
                query,
                namespace,
                trace_steps,
                structured_data,
                catalog_summary,
                conversation_history,
                trace=trace,
                retriever_strategy=retriever_strategy,
                model_id=model_id,
            )

        coros: list[tuple[str, Coroutine]] = []

        if self._graph is not None:
            hidden: dict[str, Any] = {"hide_governed": True} if hide_governed else {}
            if entity_uris:
                graph_coro = self._graph.traverse_from_uris(entity_uris, namespace, **hidden)
            else:
                graph_coro = self._graph.traverse(query, namespace, **hidden)
            coros.append(("graph_traverse", graph_coro))

        if embedding is not None and self._vector is not None:
            if exhaustive:
                coros.append(("vector_search", self._vector.search(embedding, namespace, top_k=self._exhaustive_top_k)))
            else:
                coros.append(("vector_search", self._vector.search(embedding, namespace)))

        results: dict[str, tuple[Any, int]] = {}
        degraded_sources: list[dict] = []
        timeout_map = {"vector_search": VECTOR_SEARCH_TIMEOUT_S, "graph_traverse": GRAPH_TRAVERSE_TIMEOUT_S}
        timed_coros = [(name, self._timed_safe_call(coro, timeout_s=timeout_map.get(name))) for name, coro in coros]

        # Resolve the answer language from the CURRENT question while retrieval runs,
        # so earlier turns in another language cannot decide it (see synthesizer).
        language_task = asyncio.ensure_future(self._resolve_answer_language(query, conversation_history, model_id))

        gather_start = time.perf_counter()
        gathered = await asyncio.gather(*(tc[1] for tc in timed_coros))
        gather_wall_ms = int((time.perf_counter() - gather_start) * 1000)

        for i, (name, _) in enumerate(timed_coros):
            results[name] = gathered[i]

        vec_chunks: list[Any] = []
        if "vector_search" in results:
            vec_result, vec_ms = results["vector_search"]
            vec_chunks, vec_trace = self._classify_result(
                vec_result, vec_ms, StepId.T3_VECTOR_SEARCH, VECTOR_SEARCH_TIMEOUT_S, degraded_sources
            )
            vec_chunks, dropped_chunk_count = _validated_document_chunks(vec_chunks)
            if dropped_chunk_count:
                vec_trace["status"] = "degraded"
                vec_trace["detail"] = (
                    f"{len(vec_chunks)} document chunks; "
                    f"dropped {dropped_chunk_count} anonymous or malformed document chunks"
                )
                degraded_sources.append(
                    {
                        "source": StepId.T3_VECTOR_SEARCH,
                        "reason": "missing_document_provenance",
                        "detail": vec_trace["detail"],
                    }
                )
            trace_steps.append(vec_trace)
            trace.record(
                vec_trace["step"],
                vec_trace["status"],
                vec_trace.get("durationMs", 0),
                detail=vec_trace.get("detail"),
                tool_used="opensearch",
                parallel_group=StepId.T3_RETRIEVE,
            )
        else:
            detail = "no_embedding" if self._vector is not None else "no_vector_retriever"
            trace_steps.append(
                {
                    "step": StepId.T3_VECTOR_SEARCH,
                    "status": "skipped",
                    "durationMs": 0,
                    "detail": detail,
                }
            )
            trace.record(StepId.T3_VECTOR_SEARCH, "skipped", 0, detail=detail, parallel_group=StepId.T3_RETRIEVE)

        graph_entities: list[Any] = []
        if "graph_traverse" in results:
            graph_result, graph_ms = results["graph_traverse"]
            graph_entities, graph_trace = self._classify_result(
                graph_result, graph_ms, StepId.T3_GRAPH_TRAVERSE, GRAPH_TRAVERSE_TIMEOUT_S, degraded_sources
            )
            graph_trace["graphSeedMode"] = "uri_hop" if entity_uris else "keyword"
            trace_steps.append(graph_trace)
            trace.record(
                graph_trace["step"],
                graph_trace["status"],
                graph_trace.get("durationMs", 0),
                detail=graph_trace.get("detail"),
                tool_used="neptune",
                parallel_group=StepId.T3_RETRIEVE,
                graph_seed_mode=graph_trace["graphSeedMode"],
            )
        else:
            trace_steps.append(
                {
                    "step": StepId.T3_GRAPH_TRAVERSE,
                    "status": "skipped",
                    "durationMs": 0,
                    "detail": "no_graph_traverser",
                }
            )
            trace.record(
                StepId.T3_GRAPH_TRAVERSE,
                "skipped",
                0,
                detail="no_graph_traverser",
                parallel_group=StepId.T3_RETRIEVE,
            )

        group_status = "degraded" if degraded_sources else ("skipped" if not coros else "success")
        trace.record(
            StepId.T3_RETRIEVE,
            group_status,
            0,
            wall_ms=gather_wall_ms,
            detail={"sources": [name for name, _ in timed_coros]},
        )
        logger.info(
            "t3_retrieve_done",
            wall_ms=gather_wall_ms,
            vector_status=("success" if "vector_search" in results else "skipped"),
            graph_status=("success" if "graph_traverse" in results else "skipped"),
        )

        # Catalog context trace. catalog_summary is pre-computed upstream and
        # passed in, so there is no retrieval work to time here — record 0.
        if catalog_summary is not None:
            trace_steps.append(
                {
                    "step": StepId.T3_CATALOG_CONTEXT,
                    "status": "success",
                    "durationMs": 0,
                    "detail": f"{len(catalog_summary)} metrics",
                }
            )
            trace.record(StepId.T3_CATALOG_CONTEXT, "success", 0, detail=f"{len(catalog_summary)} metrics")

        language = await self._answer_language_kwargs(language_task, trace_steps, trace)

        try:
            if on_token and hasattr(self._synthesizer, "synthesize_stream"):
                synthesis = await self._synthesizer.synthesize_stream(
                    query,
                    vec_chunks,
                    graph_entities,
                    structured_data=structured_data,
                    catalog_summary=catalog_summary,
                    conversation_history=conversation_history,
                    on_token=on_token,
                    model_id=model_id,
                    **language,
                    **({"exhaustive": True} if exhaustive else {}),
                )
            else:
                synthesis = await self._synthesizer.synthesize(
                    query,
                    vec_chunks,
                    graph_entities,
                    structured_data=structured_data,
                    catalog_summary=catalog_summary,
                    conversation_history=conversation_history,
                    model_id=model_id,
                    **language,
                    **({"exhaustive": True} if exhaustive else {}),
                )
            trace_steps.append(
                {
                    "step": StepId.T3_SYNTHESIZE,
                    "status": "success",
                    "durationMs": synthesis.duration_ms,
                }
            )
            trace.record(StepId.T3_SYNTHESIZE, "success", synthesis.duration_ms, tool_used="bedrock")
            self._record_guardrail_step(synthesis, trace_steps, trace)
        except Exception as exc:
            logger.error("synthesis_failure", error_type=type(exc).__name__, exc_info=True)
            error_detail = client_error_detail(exc)
            trace_steps.append(
                {
                    "step": StepId.T3_SYNTHESIZE,
                    "status": "error",
                    "detail": error_detail,
                }
            )
            trace.record(StepId.T3_SYNTHESIZE, "error", 0, detail=error_detail, tool_used="bedrock")
            raise

        # Cite exactly what the prompt rendered: chunks the screener dropped, or that
        # sat past the prompt cap and were never screened, are not supporting content.
        grounded_chunks = synthesis.prompt_chunks

        return Tier3Result(
            synthesized_answer=synthesis.answer,
            supporting_content=tuple(_supporting_content_from_chunk(c) for c in grounded_chunks),
            graph_context=tuple(
                {
                    "uri": e.uri,
                    "label": e.label,
                    "type": e.type,
                    "relationships": e.relationships,
                    "properties": getattr(e, "properties", {}),
                }
                for e in synthesis.graph_entities
            ),
            confidence=synthesis.confidence,
            supporting_content_truncated=len(grounded_chunks) < len(vec_chunks),
            guardrail_blocked=synthesis.guardrail_blocked,
            trace_steps=tuple(trace_steps),
            degraded_sources=tuple(degraded_sources),
            could_not_answer=synthesis.could_not_answer,
            insufficient_context=synthesis.insufficient_context,
        )

    async def _resolve_via_lexical(
        self,
        query: str,
        namespace: str,
        trace_steps: list[dict],
        structured_data: list[dict[str, Any]] | None,
        catalog_summary: list[dict[str, Any]] | None,
        conversation_history: list[dict[str, str]] | None,
        *,
        trace: TraceCollector | None = None,
        retriever_strategy: RetrieverStrategy | None = None,
        model_id: str | None = None,
    ) -> Tier3Result:
        """Delegate retrieval to the graphrag-toolkit baseline retriever.

        The retriever already degrades to an empty ``BaselineResult`` with an
        error trace step on timeout / internal error. An additional
        defensive ``try/except`` here guarantees that an unexpected raise out of
        ``retrieve`` still records an error trace step and proceeds with empties,
        so a lexical failure never fails the whole Tier 3 resolve.
        """
        if trace is None:
            trace = TraceCollector()
        degraded_sources: list[dict] = []
        lexical_retriever = self._lexical
        if lexical_retriever is None:
            raise RuntimeError("lexical retriever is not configured")
        language_task = asyncio.ensure_future(self._resolve_answer_language(query, conversation_history, model_id))
        try:
            spec = None
            if retriever_strategy is not None:
                # Map the resolved RetrieverStrategy enum to its StrategySpec for
                # the adapter (which builds/caches engines from the spec). Import
                # lazily so the hand-rolled path never pulls in the registry.
                from ..lexical.strategies import STRATEGY_REGISTRY

                spec = STRATEGY_REGISTRY[retriever_strategy]
            baseline_result = await lexical_retriever.retrieve(query, namespace, strategy=spec)
            lexical_trace_steps = [dict(step) for step in baseline_result.trace_steps]
            mapped_drop_count = int(getattr(baseline_result, "dropped_anonymous_chunks", 0) or 0)
            raw_chunks = list(baseline_result.chunks)
            vec_chunks = [chunk for chunk in raw_chunks if _is_valid_document_chunk(chunk)]
            defensive_drop_count = len(raw_chunks) - len(vec_chunks)
            dropped_chunk_count = mapped_drop_count + defensive_drop_count
            _mark_dropped_document_chunks(
                lexical_trace_steps,
                StepId.LEXICAL_BASELINE_RETRIEVE,
                dropped_chunk_count,
            )
            if dropped_chunk_count:
                degraded_sources.append(
                    {
                        "source": StepId.LEXICAL_BASELINE_RETRIEVE,
                        "reason": "missing_document_provenance",
                        "detail": f"dropped {dropped_chunk_count} anonymous or malformed document chunks",
                    }
                )
            if getattr(baseline_result, "source_inventory_unavailable", False):
                degraded_sources.append(
                    {
                        "source": StepId.LEXICAL_BASELINE_RETRIEVE,
                        "reason": SOURCE_INVENTORY_UNAVAILABLE,
                        "detail": SOURCE_INVENTORY_UNAVAILABLE_DETAIL,
                    }
                )
            if getattr(baseline_result, "scores_unranked", False):
                degraded_sources.append(
                    {
                        "source": StepId.LEXICAL_BASELINE_RETRIEVE,
                        "reason": "relevance_scores_unavailable",
                        "detail": (
                            "toolkit score preservation is not installed, so every relevance score is 0.0 "
                            "and the chunk order is not a ranking"
                        ),
                    }
                )
            trace_steps.extend(lexical_trace_steps)
            for s in lexical_trace_steps:
                trace.record(
                    s.get("step", "unknown"),
                    s.get("status", "unknown"),
                    s.get("durationMs", 0),
                    detail=s.get("detail"),
                )
            graph_entities = list(baseline_result.entities)
        except Exception as exc:
            logger.error("lexical_retrieval_unhandled_error", error_type=type(exc).__name__, exc_info=True)
            detail = "retrieval_error"
            if retriever_strategy is not None:
                detail = f"strategy={retriever_strategy}; retrieval_error"
            trace_steps.append(
                {
                    "step": StepId.LEXICAL_BASELINE_RETRIEVE,
                    "status": "error",
                    "durationMs": 0,
                    "detail": detail,
                }
            )
            trace.record(StepId.LEXICAL_BASELINE_RETRIEVE, "error", 0, detail=detail)
            vec_chunks = []
            graph_entities = []

        if catalog_summary is not None:
            trace_steps.append(
                {
                    "step": StepId.T3_CATALOG_CONTEXT,
                    "status": "success",
                    "durationMs": 0,
                    "detail": f"{len(catalog_summary)} metrics",
                }
            )
            trace.record(StepId.T3_CATALOG_CONTEXT, "success", 0, detail=f"{len(catalog_summary)} metrics")

        language = await self._answer_language_kwargs(language_task, trace_steps, trace)
        try:
            synthesis = await self._synthesizer.synthesize(
                query,
                vec_chunks,
                graph_entities,
                structured_data=structured_data,
                catalog_summary=catalog_summary,
                conversation_history=conversation_history,
                model_id=model_id,
                **language,
            )
            trace_steps.append(
                {
                    "step": StepId.T3_SYNTHESIZE,
                    "status": "success",
                    "durationMs": synthesis.duration_ms,
                }
            )
            trace.record(StepId.T3_SYNTHESIZE, "success", synthesis.duration_ms, tool_used="bedrock")
            self._record_guardrail_step(synthesis, trace_steps, trace)
        except Exception as exc:
            logger.error("synthesis_failure", error_type=type(exc).__name__, exc_info=True)
            error_detail = client_error_detail(exc)
            trace_steps.append(
                {
                    "step": StepId.T3_SYNTHESIZE,
                    "status": "error",
                    "detail": error_detail,
                }
            )
            trace.record(StepId.T3_SYNTHESIZE, "error", 0, detail=error_detail, tool_used="bedrock")
            raise

        # Cite exactly what the prompt rendered: chunks the screener dropped, or that
        # sat past the prompt cap and were never screened, are not supporting content.
        grounded_chunks = synthesis.prompt_chunks
        return Tier3Result(
            synthesized_answer=synthesis.answer,
            supporting_content=tuple(_supporting_content_from_chunk(c) for c in grounded_chunks),
            graph_context=tuple(
                {
                    "uri": e.uri,
                    "label": e.label,
                    "type": e.type,
                    "relationships": e.relationships,
                    "properties": getattr(e, "properties", {}),
                }
                for e in synthesis.graph_entities
            ),
            confidence=synthesis.confidence,
            supporting_content_truncated=len(grounded_chunks) < len(vec_chunks),
            guardrail_blocked=synthesis.guardrail_blocked,
            trace_steps=tuple(trace_steps),
            degraded_sources=tuple(degraded_sources),
            could_not_answer=synthesis.could_not_answer,
            insufficient_context=synthesis.insufficient_context,
        )

    async def _resolve_answer_language(
        self, query: str, conversation_history: list[dict[str, str]] | None, model_id: str | None
    ) -> tuple[str, bool]:
        """The current question's language tag (or ``""``) and whether detection timed out.

        Bounded by :data:`ANSWER_LANGUAGE_TIMEOUT_S`, counted from when the task
        starts (alongside retrieval). Never raises.
        """
        resolver = getattr(self._synthesizer, "resolve_answer_language", None)
        if resolver is None:
            return "", False
        try:
            tag = await asyncio.wait_for(
                resolver(query, conversation_history, model_id=model_id), timeout=ANSWER_LANGUAGE_TIMEOUT_S
            )
        except TimeoutError:
            logger.warning("answer_language_detect_timeout", timeout_s=ANSWER_LANGUAGE_TIMEOUT_S)
            return "", True
        except Exception as exc:  # noqa: BLE001 - an unresolved language keeps the old directive.
            logger.warning("answer_language_resolve_error", error_type=type(exc).__name__)
            return "", False
        return (tag if isinstance(tag, str) else ""), False

    @staticmethod
    async def _answer_language_kwargs(
        language_task: asyncio.Future[tuple[str, bool]], trace_steps: list[dict], trace: TraceCollector
    ) -> dict[str, str]:
        """Await the resolved language; record it and return the synthesis kwargs.

        Only a resolved tag is recorded and passed, so a request whose language
        is not resolved (a single-turn question, or a follow-up that leaves the
        language to the model) keeps its previous trace and its "match the
        question's language" directive. A detection that timed out is recorded
        as ``timeout`` so a slow request shows why.
        """
        tag, timed_out = await language_task
        if timed_out:
            detail = f"exceeded {ANSWER_LANGUAGE_TIMEOUT_S:g}s; prompts match the question's language"
            trace_steps.append({"step": "answer_language", "status": "timeout", "durationMs": 0, "detail": detail})
            trace.record("answer_language", "timeout", 0, detail=detail)
            return {}
        if not tag:
            return {}
        trace_steps.append({"step": "answer_language", "status": "success", "durationMs": 0, "detail": tag})
        trace.record("answer_language", "success", 0, detail=tag)
        return {"answer_language": tag}

    def _record_guardrail_step(
        self, synthesis: SynthesisResult, trace_steps: list[dict], trace: TraceCollector
    ) -> None:
        """Emit a positive guardrail step so the UI can distinguish "ran and passed" from "did not run".

        Cedar/Firewall already do this via their own trace steps. Only recorded
        when the synthesizer is configured with a guardrail (otherwise the
        guardrail didn't run and the absence of this step correctly renders as
        n/a).
        """
        if not self._synthesizer.has_guardrail:
            return
        guardrail_status = "denied" if synthesis.guardrail_blocked else "success"
        trace_steps.append(
            {
                "step": StepId.T3_GUARDRAIL,
                "status": guardrail_status,
                "durationMs": 0,
            }
        )
        trace.record(StepId.T3_GUARDRAIL, guardrail_status, 0, tool_used="bedrock-guardrail")

    @staticmethod
    def _classify_result(
        result: Any, duration_ms: int, source_name: str, timeout_s: float, degraded_sources: list[dict]
    ) -> tuple[list, dict]:
        """Classify a retrieval result as success/timeout/error and build trace entry.

        Returns (data_list, trace_dict). Mutates degraded_sources if degraded.
        """
        is_timeout = isinstance(result, TimeoutError)
        is_error = isinstance(result, Exception) and not is_timeout
        data = result if not isinstance(result, Exception) else []

        if is_timeout:
            status = "timeout"
            detail = f"Exceeded {timeout_s}s timeout"
            degraded_sources.append({"source": source_name, "reason": "timeout", "detail": detail})
        elif getattr(result, "source_inventory_unavailable", False):
            status = "degraded"
            detail = SOURCE_INVENTORY_UNAVAILABLE_DETAIL
            degraded_sources.append({"source": source_name, "reason": SOURCE_INVENTORY_UNAVAILABLE, "detail": detail})
        elif is_error:
            status = "error"
            detail = "retrieval_error"
            # ``degradedSources`` reaches the client, so carry the exception type,
            # never its message (backend text, hostnames). ``_safe_call`` logged it.
            degraded_sources.append({"source": source_name, "reason": "error", "detail": type(result).__name__})
        else:
            status = "success"
            detail = f"{len(data)} items"

        trace = {"step": source_name, "status": status, "durationMs": duration_ms, "detail": detail}
        return data, trace

    @staticmethod
    async def _safe_call(coro: Coroutine[Any, Any, T]) -> T | Exception:
        try:
            return await coro
        except Exception as e:
            logger.warning("retrieval_partial_failure", error_type=type(e).__name__, error_msg=str(e))
            return e

    @classmethod
    async def _timed_safe_call(
        cls, coro: Coroutine[Any, Any, T], *, timeout_s: float | None = None
    ) -> tuple[T | Exception, int]:
        """Execute a coroutine with timing and optional per-source timeout.

        Returns (result_or_exception, duration_ms). On timeout, returns
        an asyncio.TimeoutError as the result (not raised).
        """
        start = time.perf_counter()
        if timeout_s is not None:
            try:
                result = await asyncio.wait_for(cls._safe_call(coro), timeout=timeout_s)
            except TimeoutError:
                logger.warning("retrieval_timeout", timeout_s=timeout_s)
                result = TimeoutError(f"Exceeded {timeout_s}s timeout")
        else:
            result = await cls._safe_call(coro)
        return result, int((time.perf_counter() - start) * 1000)
