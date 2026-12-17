# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Agentic Retriever session orchestration.

:class:`AgenticRetriever` is the Tier 3 agentic path. It owns one reasoning
session per request and returns the frozen
:class:`~coa_serve.tier3.knowledge_retriever.Tier3Result`, so
``Orchestrator._run_tier3`` and ``ResponseAssembler.assemble_tier3`` consume its
output unchanged. One :class:`BudgetClock` and one :class:`AccumulatedContext` are
shared across every Sub_Question and Exploration_Branch, so the time budget, step
cap and fan-out cap are enforced for the whole request. Every tool invocation is
scoped to the request Namespace.

Import discipline: this module imports only dependency-free siblings and the
graphrag-free :class:`Tier3Result` at load. The controller, decomposer,
synthesizer, registry, embed client and trace collector are typed under
``TYPE_CHECKING``, so importing this module never pulls ``graphrag_toolkit`` into
``sys.modules``.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from coa_common.language_tags import primary_language

from ...exceptions import AccessDeniedError
from ...namespace_language import current_label_preference
from ...query_utils import validate_namespace
from ...request_caps import token_cap
from ...trace import client_error_detail
from ..knowledge_retriever import Tier3Result, _has_document_provenance, _supporting_content_from_chunk
from ..synthesizer import _NO_LANGUAGE_TAGS, fit_chunks_to_budget, synth_max_context_chars
from .budget import DEADLINE_MARGIN_S, BudgetClock, within_deadline
from .context import AccumulatedContext
from .controller import PendingSql, _apply_shacl_hook, insufficiency_reason, take_pending_sql
from .models import StopReason, SubQuestion
from .tools.base import ToolResult
from .tools.document_tool import DEFAULT_MAX_CHARS, DOCUMENT_CHUNK_PREFIX, rank_source_documents
from .tools.document_tool import TOOL_NAME as READ_DOCUMENT_TOOL
from .tools.find_documents_tool import TOOL_NAME as FIND_DOCUMENTS_TOOL
from .tools.metric_tool import METRIC_LOOKUP_TOOL
from .tools.ontology_tool import TOOL_NAME as ONTOLOGY_LOOKUP_TOOL
from .tools.search_documents_tool import TOOL_NAME as SEARCH_DOCUMENTS_TOOL
from .tools.structured_tool import NL_TO_SPARQL_TOOL, NL_TO_SQL_TOOL

if TYPE_CHECKING:  # pragma: no cover - typing only, no runtime/graphrag import
    from ...clients.base import LLMClient
    from ...deadline import Deadline
    from ...trace import TraceCollector
    from ..graph_traverser import GraphEntity
    from ..synthesizer import SynthesisResult, Synthesizer
    from ..vector_retriever import ChunkResult
    from .budget import AgenticBudgetConfig
    from .controller import ReasoningController, ShaclHook
    from .decompose import DecompositionPlanner
    from .ontology import Ontology
    from .tools.registry import ToolRegistry

logger = structlog.get_logger(__name__)


def _last_executed_queries(ctx: AccumulatedContext) -> tuple[str | None, str | None]:
    """Return the last executed (SQL, SPARQL) statements from the session.

    Deep Reasoning may run several structured statements across its sub-questions;
    Standard mode exposes a single ``queryUsed`` / ``sparqlGenerated``. To match
    that shape we surface the LAST statement of each kind — the one that produced
    the numbers closest to the final answer. Returns ``(None, None)`` when the
    session ran no structured tool (a document/graph-only answer).
    """
    sql: str | None = None
    sparql: str | None = None
    for eq in ctx.executed_queries:
        if eq.kind == "sql":
            sql = eq.query
        elif eq.kind == "sparql":
            sparql = eq.query
    return sql, sparql


# Floor for the synthesis timeout, so a session that has used its whole
# Time_Budget still gets a real synthesis attempt. It must clear real synthesis
# latency (measured p99 40.1s) or the timeout replaces good answers with the
# cruder working answer.
_MIN_SYNTHESIS_TIMEOUT_S = 60.0

# Per-text budget for screening the planner's working answer with the retrieval
# guardrail before it reaches synthesis or becomes the timeout fallback. Matches
# the chunk screener's per-chunk budget (chunk_screener._DEFAULT_TIMEOUT_MS).
_WORKING_ANSWER_SCREEN_TIMEOUT_S = 2.0

# Tools withheld from the planner on a namespace with no structured source. Only
# the structured (DATABASE-backed) tools belong here — retrieval over document
# chunks / the graph is always applicable. Kept as a module constant so the gate
# and the factory agree on exactly which tools are "structured".
_STRUCTURED_TOOL_NAMES: frozenset[str] = frozenset({NL_TO_SQL_TOOL, NL_TO_SPARQL_TOOL, METRIC_LOOKUP_TOOL})

# Tools withheld on a namespace with no UNSTRUCTURED (DOCUMENTS) source — the
# mirror of the above. These all read the DOCUMENTS-derived chunk/topic vector
# indexes, which do not exist on a structured-only namespace, so offering them
# there wastes reasoning steps on retrievals that can only come back empty.
#
# Passing ``embedding=None`` (what the standard path relies on) is NOT sufficient
# here: ``vector_tool`` accepts EITHER a precomputed embedding OR raw query text
# and re-embeds in the latter case, so it would still search a nonexistent index.
# Withholding the tools from the planner is the only effective gate.
#
# ``graph_traversal`` is deliberately EXCLUDED from this set: it walks the graph,
# which exists for structured namespaces too.
_UNSTRUCTURED_TOOL_NAMES: frozenset[str] = frozenset(
    {"vector_search", "chunk_window"}
    | {
        f"strategy:{name}"
        for name in (
            "chunk_based",
            "chunk_based_semantic",
            "entity_based",
            "entity_context",
            "entity_network",
            "topic_based",
            "traversal",
            "topic_beam",
        )
    }
)


# Tools that exist in the registry but are offered to the planner only when the
# request opts in through ``options``. Withholding them by default keeps a request
# that does not ask for them on exactly the pre-existing tool set and prompt.
#   • ``read_document`` — opt in with ``options.readDocument = true``.
#   • ``find_documents`` — opt in with ``options.entityRouting = true``.
#   • ``search_documents`` — opt in with ``options.exhaustiveSearch = true``.
_OPT_IN_TOOL_NAMES: frozenset[str] = frozenset({READ_DOCUMENT_TOOL, FIND_DOCUMENTS_TOOL, SEARCH_DOCUMENTS_TOOL})

# ``options.ontologyLookupMode`` values. ``planner`` (the default, also used for an
# absent or unrecognized value) leaves ontology_lookup as a planner-selectable tool.
# ``preload`` resolves the ontology once at session start, concurrently with
# decomposition and OUTSIDE the step budget, then withholds the tool from the
# planner: the planner still sees the ontology's edge types in its context summary,
# but no reasoning step (nor the sufficiency check that follows a successful step)
# is spent on fetching it — once per parallel sub-question in the planner mode.
ONTOLOGY_MODE_PRELOAD = "preload"

# A guardrail privacy-mask placeholder left in the question (e.g. "{NAME}").
_MASK_PLACEHOLDER_RE = re.compile(r"\{[A-Z][A-Z_]*\}")

# options.prefetchMode (see ``_prefetch``). "assess" is the only value: gather the
# obvious evidence before the loop, check sufficiency once, and skip the loop when it
# is enough. The prefetch reads this many top source documents, adds at most this
# much full-document text, skips a window smaller than the minimum, and does not
# start the reads with less usable time (after the synthesis reserve) than this.
PREFETCH_ASSESS = "assess"
_PREFETCH_READ_DOCS = 2
_PREFETCH_TEXT_BUDGET = 60_000
_PREFETCH_MIN_WINDOW = 2_000
# Below this much time left, the prefetch does not start (a call could not finish).
_PREFETCH_MIN_TIME_S = 1.0
# options.sqlResultCheck: the least tool time worth starting a SQL rewrite with.
_SQL_REVISE_MIN_TIME_S = 10.0


class _RequestTools:
    """A request-scoped view of the registry with some tools replaced by variants.

    The registry is process-wide; a per-request option that changes how a tool
    behaves and is described (``options.readDocumentAnchor``) swaps in a variant
    for this request only. ``get`` / ``specs`` / ``names`` mirror
    :class:`ToolRegistry`, which is all the controller uses.
    """

    def __init__(self, registry: Any, overrides: dict[str, Any]) -> None:
        """Wrap ``registry``, answering ``overrides`` names with their variant tools."""
        self._registry = registry
        self._overrides = overrides

    def get(self, name: str) -> Any:
        """The variant for ``name`` when overridden, else the registered tool."""
        return self._overrides.get(name) or self._registry.get(name)

    def names(self) -> list[str]:
        """Registered tool names (variants keep their tool's name)."""
        return self._registry.names()

    def specs(self, *, exclude: frozenset[str] | None = None) -> list[dict]:
        """The registry's specs with overridden tools described by their variant."""
        specs = self._registry.specs(exclude=exclude)
        for spec in specs:
            variant = self._overrides.get(spec["name"])
            if variant is not None:
                spec.update(
                    description=variant.description,
                    input_schema=variant.input_schema,
                    output_schema=variant.output_schema,
                )
        return specs


@dataclass(frozen=True)
class _FinalSearch:
    """Handle for the guaranteed-final-search task launched alongside the loop.

    ``tool`` is the resolved semantic retrieval tool (``None`` when none was
    registered); ``task`` is the in-flight ``asyncio`` future for its invocation
    (``None`` when there was no tool to invoke); ``start`` is the launch
    ``perf_counter`` used to report the incorporated step's duration.
    """

    tool: Any | None
    task: Any | None
    start: float


OnTokenCallback = Callable[[str], Awaitable[None]]


class AgenticRetriever:
    """Tier 3 agentic path — same ``resolve`` contract as ``KnowledgeRetriever``.

    A single instance is built once per process by the registry factory and reused across
    requests; per-request state lives entirely on the
    :class:`BudgetClock` and :class:`AccumulatedContext` created inside
    :meth:`resolve`, so the retriever itself is stateless and safe to share.

    Args:
        registry: The internal :class:`ToolRegistry` the controller selects Tools
            from. Never exposed outside the Serve_Layer.
        controller: The :class:`ReasoningController` that drives one
            Sub_Question's Reasoning_Loop. Reused across every queued item.
        decomposer: The :class:`DecompositionPlanner` that splits the input
            question into Sub_Questions.
        synthesizer: The existing guardrailed :class:`Synthesizer` used for the
            single final synthesis call.
        budget: The :class:`AgenticBudgetConfig` whose four budgets bound every
            session; a fresh :class:`BudgetClock` is built from it per request.
        embed_client: Optional planner/embedding :class:`LLMClient`. Held for
            parity with the design and for tools that embed sub-question text; the
            session orchestration itself does not call it directly.
        clock_source: Monotonic time source (seconds) injected into the per-request
            :class:`BudgetClock`. Defaults to :func:`time.monotonic`; tests inject
            a manually advanced source to drive time deterministically.
        final_semantic_search: When ``True`` (default), the session ALWAYS runs a
            standard ``strategy:chunk_based_semantic`` search of the original query
            as a final step (after the reasoning loop, before synthesis), so every
            session combines the ontology-guided graph exploration with the
            baseline semantic retrieval. Disabled in tests that isolate the
            planner-driven loop.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        controller: ReasoningController,
        decomposer: DecompositionPlanner,
        synthesizer: Synthesizer,
        budget: AgenticBudgetConfig,
        *,
        embed_client: LLMClient | None = None,
        clock_source: Callable[[], float] = time.monotonic,
        final_semantic_search: bool = True,
        synthesize_working_answer_only: bool = False,
        synthesize_without_working_answer: bool = False,
        chunk_screener: Any | None = None,
    ) -> None:
        """Wire the registry, controller, decomposer, synthesizer, budget, and flags."""
        self._registry = registry
        self._controller = controller
        self._decomposer = decomposer
        self._synthesizer = synthesizer
        self._budget = budget
        self._embed_client = embed_client
        self._clock_source = clock_source
        self._final_semantic_search = final_semantic_search
        # Same retrieval-guardrail screener the synthesizer gets. Held here so the
        # planner's working answer — written from unscreened documents — is screened
        # with it before synthesis or the timeout fallback (_screen_working_answer).
        # None (no retrieval guardrail configured) leaves working-answer screening
        # off, as chunk screening is off then too.
        self._chunk_screener = chunk_screener
        # Experiment flag (idea-2 ablation): when True, the final synthesis is
        # given ONLY the agent's grounded running best-guess (working_answer) and
        # NONE of the gathered chunks/entities — to measure how good the interim
        # grounded answer alone is, versus full synthesis over the chunk set. The
        # reasoning loop still runs identically; only what synthesis SEES changes.
        self._synthesize_working_answer_only = synthesize_working_answer_only
        # Experiment flag (idea-2 ablation, complement of the above): when True, the
        # final synthesis is given the full chunks/entities but NOT the working_answer
        # (no <agent_preliminary_findings> block). Ideas 3 and 4 — and the working
        # answer's influence on the reasoning LOOP (it is still computed by assess()
        # and fed back into the planner each step) — are unchanged. Isolates whether
        # injecting the interim answer into the FINAL synthesis helps/hurts/no-ops.
        self._synthesize_without_working_answer = synthesize_without_working_answer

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
        retriever_strategy: Any | None = None,
        has_structured_source: bool = True,
        has_unstructured_source: bool = True,
        exclude_tools: frozenset[str] = frozenset(),
        withheld_metrics: frozenset[str] = frozenset(),
        profile: dict | None = None,
        options: dict | None = None,
        model_id: str | None = None,
        schema_visible: bool = False,
        shacl_hook: ShaclHook | None = None,
        exhaustive: bool = False,
        deadline: Deadline | None = None,
        **_: Any,
    ) -> Tier3Result:
        """Run one agentic reasoning session and synthesize a best-effort answer.

        Mirrors ``KnowledgeRetriever.resolve`` so the orchestrator can call either
        path interchangeably; the agentic-irrelevant keyword arguments
        (``entity_uris``, ``tier2_sparql_hint``, ``structured_data``,
        ``retriever_strategy``) are accepted for signature parity and ignored.

        Args:
            query: The natural-language question to resolve.
            namespace: The originating request Namespace; every Tool invocation,
                Sub_Question, and Exploration_Branch in the session is scoped to it
                (Req 1.5).
            embedding: Optional pre-computed query embedding (passed through to the
                planner / tools; the session does not require it).
            entity_uris: Accepted for ``KnowledgeRetriever.resolve`` signature
                parity; ignored by the agentic path.
            tier2_sparql_hint: Accepted for signature parity; ignored.
            catalog_summary: Optional metric definitions supplied to synthesis.
            structured_data: Accepted for signature parity; ignored (the agentic
                path gathers its own structured rows via the structured tools).
            conversation_history: Optional prior turns supplied to synthesis.
            on_token: Optional streaming callback for synthesis tokens.
            trace: The session :class:`TraceCollector`; one is created when absent.
            retriever_strategy: Accepted for signature parity; ignored.
            has_structured_source: Whether the namespace has a DATABASE source; when
                False the structured (SQL/SPARQL) tools are withheld from the planner.
            has_unstructured_source: Whether the namespace has a DOCUMENTS source;
                when False the chunk/topic vector tools are withheld from the planner.
            exclude_tools: Additional tool names to withhold from the planner for
                this request (per-request ablation via ``options.excludeTools``).
            withheld_metrics: Ids of governed metrics Tier 1 declined because the
                question qualifies them (e.g. "last quarter"). ``metric_lookup`` neither
                lists nor runs them, since it runs a metric over its whole period.
            profile: Optional authenticated caller profile threaded to the tools
                out-of-band (e.g. for structured-query authorization).
            options: Optional per-request options bag threaded to the tools
                out-of-band.
            model_id: Optional per-request model id override for synthesis / tools.
            schema_visible: Whether the caller may see generated SQL (resolved by the
                orchestrator: ``includeDebugInfo`` plus ``viewSource``). Only then may
                the answer name the tables and columns behind its numbers.
            shacl_hook: Optional SHACL validator threaded into the reasoning
                loop; validates each structured tool's ``(rows, columns)`` against
                the published shapes (informational), and withholds flagged rows
                when per-request blocking is on — consistent with Standard mode.
                ``None`` disables agentic validation.
            exhaustive: The router's enumeration flag. Diversifies the final
                synthesis window to one chunk per distinct document.
            deadline: The request's deadline. The session's time budget is cut to what it leaves (see
                :func:`.budget.within_deadline`), so the session stops before the request times out.

        Returns:
            A :class:`Tier3Result` with ``synthesized_answer``,
            ``supporting_content``, ``graph_context``, ``confidence``,
            ``guardrail_blocked``, ``degraded_sources``, and ``partial`` populated
            per Requirements 1.4, 7, 8, and 9.
        """
        if trace is None:
            from ...trace import TraceCollector as _TraceCollector

            trace = _TraceCollector()

        # Namespace scoping: validate the request Namespace and use
        # it — and only it — to scope every Tool invocation below. There is no path
        # by which a Sub_Question or branch can target a different Namespace; the
        # request Namespace is threaded into the controller for every queued item.
        validate_namespace(namespace)

        opts = options or {}
        effective = within_deadline(self._budget, deadline)
        if deadline is not None and effective.time_budget_s < self._budget.time_budget_s:
            # Tier 1 and Tier 2 spent part of the request: without this the session ending on its time budget looks
            # like one that used its whole configured budget.
            logger.info(
                "agentic_budget_cut_to_deadline",
                namespace=namespace,
                configured_s=self._budget.time_budget_s,
                effective_s=round(effective.time_budget_s, 1),
                request_remaining_s=round(deadline.remaining_s(), 1),
                request_spent=deadline.remaining_s() <= DEADLINE_MARGIN_S,
            )
        clock = BudgetClock(effective, clock=self._clock_source)
        clock.started()
        ctx = AccumulatedContext()
        trace.record("agentic_session_start", "success", 0, detail=query[:80])
        # options.tokenCaps.planner / options.plannerParseRetry ride on the context
        # (the planner is stateless); unset leaves the planner's own defaults.
        ctx.planner_max_tokens = token_cap(opts, "planner")
        ctx.planner_parse_retry = opts.get("plannerParseRetry") is True
        # options.sufficiencyGuards: hold back a positive sufficiency check while a top
        # name-matched document has been read only in part.
        ctx.sufficiency_guards = opts.get("sufficiencyGuards") is True
        # options.sqlInAnswer: the SQL behind the rows reaches the answer step.
        ctx.sql_in_answer = opts.get("sqlInAnswer") is True
        # Whether the answer may name the tables and columns behind the rows: only for a
        # caller who may see the generated SQL itself (includeDebugInfo + viewSource,
        # resolved by the orchestrator). Never read from request options.
        ctx.schema_visible = schema_visible is True
        # The router flagged an enumeration over a document set: carried to the final
        # synthesis so it diversifies the screened window to one chunk per document.
        ctx.exhaustive = exhaustive is True
        # options.singleCallSteps: one model call per loop step (the next-step call
        # also decides when to stop) instead of a step call plus a sufficiency call.
        ctx.single_call_steps = opts.get("singleCallSteps") is True

        # Composition-gate the tools BOTH ways, so the planner is only ever offered
        # tools that can actually produce a result on this namespace:
        #   • no structured (DATABASE) source  → withhold ``nl_to_sql``
        #   • no unstructured (DOCUMENTS) source → withhold the chunk/topic vector
        #     retrievers (all ``strategy:*``, ``vector_search``, ``chunk_window``)
        # A MIXED namespace withholds nothing — either kind of tool might answer, so
        # the planner chooses. Fail-open: both flags default True, so an unknown
        # composition never hides a tool that might answer.
        composition_gated: frozenset[str] = frozenset()
        if not has_structured_source:
            composition_gated |= _STRUCTURED_TOOL_NAMES
        if not has_unstructured_source:
            composition_gated |= _UNSTRUCTURED_TOOL_NAMES
        # Union: automatic composition gating PLUS any per-request ablation
        # (options.excludeTools). Exclusion gates only the planner; the guaranteed
        # final semantic search resolves its own tool and is never gated.
        requested_gated = composition_gated | exclude_tools

        # Option-gated tools stay withheld unless the request's options turn them on
        # (the recommended defaults do, see ``defaults.py``). Not traced: withholding
        # them is not a gating decision. read_document has
        # nothing to read on a namespace with no DOCUMENTS source.
        option_gated = _OPT_IN_TOOL_NAMES
        tools: Any = self._registry
        overrides: dict[str, Any] = {}
        # options.entityRouting: offer find_documents (names -> source documents),
        # extract the question's named terms during decomposition and route them
        # once up front.
        entity_routing = opts.get("entityRouting") is True and has_unstructured_source
        if entity_routing:
            option_gated -= {FIND_DOCUMENTS_TOOL}
        if opts.get("readDocument") is True and has_unstructured_source:
            option_gated -= {READ_DOCUMENT_TOOL}
            # options.readDocumentAnchor: offer the anchored reader (windows centred
            # on a passage the loop retrieved, or a phrase) instead of offset paging.
            if opts.get("readDocumentAnchor") is True:
                variant = getattr(self._registry.get(READ_DOCUMENT_TOOL), "anchored_variant", None)
                if callable(variant):
                    overrides[READ_DOCUMENT_TOOL] = variant()
        # options.exhaustiveSearch: offer the breadth-first, dedup-by-document search
        # for exhaustive-aggregation questions. Reads the chunk index, so it needs a
        # DOCUMENTS source; withheld otherwise (stays in option_gated).
        if opts.get("exhaustiveSearch") is True and has_unstructured_source:
            option_gated -= {SEARCH_DOCUMENTS_TOOL}
        # options.sqlWithEvidence: nl_to_sql hands the gathered document evidence
        # (read windows, raw mentions, top chunks) to the SQL writer.
        if opts.get("sqlWithEvidence") is True:
            variant = getattr(self._registry.get(NL_TO_SQL_TOOL), "evidence_variant", None)
            if callable(variant):
                overrides[NL_TO_SQL_TOOL] = variant()
            else:
                logger.warning("agentic_option_unavailable", option="sqlWithEvidence", tool=NL_TO_SQL_TOOL)
                trace.record(
                    "option_unavailable",
                    "skipped",
                    clock.elapsed_ms(),
                    detail=f"sqlWithEvidence: {NL_TO_SQL_TOOL} has no evidence variant",
                    tool_used=NL_TO_SQL_TOOL,
                )
        # options.sqlRevision: nl_to_sql also takes a 'revise' reason (see the tool).
        if opts.get("sqlRevision") is True:
            current = overrides.get(NL_TO_SQL_TOOL) or self._registry.get(NL_TO_SQL_TOOL)
            variant = getattr(current, "revision_variant", None)
            if callable(variant):
                overrides[NL_TO_SQL_TOOL] = variant()
        # metric_lookup is offered only with a catalogue to name from: the namespace's
        # governed metrics the caller's grant permits, listed in its description.
        # Looked up with getattr: the other lookups above run only under an option,
        # this one on every request, and a registry need not provide get().
        get_tool = getattr(self._registry, "get", None)
        metric_tool = get_tool(METRIC_LOOKUP_TOOL) if callable(get_tool) else None
        # Whether the first pass may fetch the governed metric: a structured source and the
        # tool not withheld by composition/ablation. NOT conditioned on the catalogue — an
        # empty catalogue (the caller's grant permits none of the namespace's metrics) must
        # still run the fetch, so a question that matches a governed metric is denied here
        # exactly as Tier 1 denies it, instead of being answered by nl_to_sql. The empty
        # catalogue only hides the tool from the planner (see the override built below).
        metric_prefetch_allowed = has_structured_source and METRIC_LOOKUP_TOOL not in requested_gated

        # options.ontologyLookupMode == "preload": resolve the ontology up front and
        # take the tool away from the planner. Only when the planner could have used
        # it (registered and not already withheld for this request).
        ontology_tool = None
        if opts.get("ontologyLookupMode") == ONTOLOGY_MODE_PRELOAD and ONTOLOGY_LOOKUP_TOOL not in requested_gated:
            ontology_tool = self._registry.get(ONTOLOGY_LOOKUP_TOOL)
            if ontology_tool is not None:
                option_gated |= {ONTOLOGY_LOOKUP_TOOL}

        # Out-of-band per-request context handed to every Tool invocation, NOT routed
        # through the planner's tool inputs (``validate_inputs`` rejects keys outside a
        # tool's input_schema). Structured tools need the profile: SQLFirewall/Cedar
        # fail CLOSED on an empty profile, so without it every nl_to_sql / nl_to_sparql
        # call is an AccessDeniedError silently rendered as "0 rows".
        tool_context = {"profile": profile or {}, "options": opts, "model_id": model_id}
        # options.sqlOriginalQuestion: the structured tools also get the user's
        # original question (decomposed sub-questions can drop its constraints).
        if opts.get("sqlOriginalQuestion") is True:
            tool_context["original_question"] = query
        # options.sqlComputeMetric: the structured tools let the SQL writer compute a
        # requested metric and select its inputs. Passed here, not read from the
        # request options by the writer, so a direct Tier-2 answer keeps its shape.
        if opts.get("sqlComputeMetric") is True:
            tool_context["compute_metric"] = True
        if withheld_metrics:
            tool_context["withheld_metrics"] = withheld_metrics
        if requested_gated:
            trace.record(
                "tools_gated",
                "success",
                clock.elapsed_ms(),
                detail=(
                    f"withholding {sorted(requested_gated)}"
                    f"{' (composition)' if composition_gated else ''}"
                    f"{' (request ablation)' if exclude_tools else ''}"
                ),
            )

        # Launch the guaranteed final semantic search concurrently with the reasoning
        # loop: it runs over the original query and reads nothing from the accumulated
        # context, so its I/O overlaps decompose + the loop, then is incorporated
        # deterministically after the loop by ``_finish_final_semantic_search``.
        # Skipped when the namespace has no DOCUMENTS source (no chunk index to search).
        final_search = (
            self._start_final_semantic_search(query, namespace, clock, embedding=embedding)
            if has_unstructured_source
            else None
        )

        # Ontology preload runs concurrently with decomposition (both are needed
        # before the loops start: forked sub-contexts copy the resolved ontology).
        ontology_preload = (
            asyncio.ensure_future(self._preload_ontology(ontology_tool, namespace, clock, trace))
            if ontology_tool is not None
            else None
        )

        # Kick the catalogue read off concurrently (it may read Neptune on a cold or stale
        # namespace). Created here, immediately before the decompose guard that cancels it,
        # so a synchronous raise in the setup above cannot leak it; it is awaited after
        # decomposition, below, so its I/O overlaps the concurrent work (decompose, the
        # final search, the ontology preload) instead of delaying the request.
        catalogue_task = (
            asyncio.ensure_future(metric_tool.catalogue(namespace, profile))
            if metric_tool is not None and metric_prefetch_allowed
            else None
        )

        # 1. Decompose the question into >= 1 Sub_Questions (Req 13.1-13.3). The
        # decomposer is best-effort and never raises (it degrades to a single
        # Sub_Question), so no guard is needed here. The same call reports the
        # question's language, resolved once, so the planner and synthesizer are
        # told the language rather than each guessing it.
        named_terms: list[str] = []
        decompose_with_language = getattr(self._decomposer, "decompose_with_language", None)
        decompose_with_terms = getattr(self._decomposer, "decompose_with_terms", None)
        try:
            if entity_routing and callable(decompose_with_terms):
                sub_questions, detected, named_terms = await decompose_with_terms(query, trace)
            elif callable(decompose_with_language):
                sub_questions, detected = await decompose_with_language(query, trace)
            else:
                sub_questions, detected = await self._decomposer.decompose(query, trace), ""
        except BaseException:
            # A cancelled request must not leave the preload or the catalogue read running.
            if ontology_preload is not None:
                ontology_preload.cancel()
            if catalogue_task is not None:
                catalogue_task.cancel()
            raise
        # Finalize the metric tool override now the catalogue read has completed (it ran
        # concurrently with decomposition above). A non-empty catalogue is listed in the
        # tool's description so the planner can name from it; an empty one withholds the
        # tool from the planner — the first-pass fetch still runs and still grant-checks it.
        fetched_catalogue = await catalogue_task if catalogue_task is not None else []
        metric_catalogue = [m for m in fetched_catalogue if m.get("metric_id") not in withheld_metrics]
        if withheld_metrics:
            # Recorded as tools_gated, a step the trace UI already labels.
            trace.record(
                "tools_gated",
                "success",
                clock.elapsed_ms(),
                detail=f"metric_lookup withholding {sorted(withheld_metrics)} (Tier 1 qualifier decline)",
            )
        if metric_catalogue:
            overrides[METRIC_LOOKUP_TOOL] = metric_tool.for_request(metric_catalogue)
        else:
            option_gated |= {METRIC_LOOKUP_TOOL}
        if overrides:
            tools = _RequestTools(self._registry, overrides)
        excluded_tools = requested_gated | option_gated
        # A tag that names no language (``und`` for a bare "CMP-3?") is not the
        # question's language. Treat it as undetected, as the standard path does, so a
        # follow-up keeps the generic directive and leans on the user's earlier questions.
        if detected and primary_language(detected) in _NO_LANGUAGE_TAGS:
            detected = ""
        ctx.answer_language = detected or (current_label_preference().preferred_tag or "")
        ctx.answer_language_detected = bool(detected)
        trace.record(
            "answer_language",
            "success" if ctx.answer_language else "skipped",
            clock.elapsed_ms(),
            detail=ctx.answer_language or "unresolved; prompts match the question's language",
        )
        if ontology_preload is not None:
            preloaded = await ontology_preload
            if preloaded is not None:
                ctx.ontology = preloaded
        if entity_routing:
            if opts.get("loopFixes") is True:
                # A privacy-mask placeholder ({NAME}, {EMAIL}, ...) is not a searchable name.
                named_terms = [t for t in named_terms if not _MASK_PLACEHOLDER_RE.search(t)]
            await self._route_named_terms(named_terms, ctx, clock, trace, namespace=namespace)

        # options.prefetchMode = "assess": gather the obvious evidence before the loop,
        # in parallel and outside the step budget — the baseline semantic search, the
        # SQL writer on the whole question, and reads of the top documents — so the
        # planner does not spend its first steps (two LLM calls each) finding them.
        # One sufficiency check follows; the loop is skipped when the evidence
        # already answers the question and runs as usual otherwise.
        skip_loop = False
        prefetched = False
        speculative: list[asyncio.Future] = []
        speculate: Callable[[], Awaitable[Tier3Result]] | None = None
        fast_path = opts.get("prefetchMode") == PREFETCH_ASSESS and opts.get("fastPathSpeculation") is True
        # options.fastPathSpeculation: write the answer while the "enough?" check runs,
        # and keep it only if the check passes (blocking responses only; a streamed
        # answer must not start before the decision).
        if fast_path and on_token is None:

            def speculate() -> Awaitable[Tier3Result]:
                return self._synthesize_and_build(
                    query,
                    ctx,
                    clock,
                    trace,
                    catalog_summary=catalog_summary,
                    conversation_history=conversation_history,
                    on_token=None,
                    synth_max_tokens=token_cap(opts, "synthesizer"),
                )

        # One try/finally from the prefetch to the end of the loop, so a prefetch SQL
        # call kept running (options.keepSlowSql) is never left behind, whatever
        # returns or raises in between.
        try:
            if opts.get("prefetchMode") == PREFETCH_ASSESS:
                await self._finish_final_semantic_search(final_search, ctx, trace, clock)
                final_search = None
                prefetched = True
                skip_loop = await self._prefetch(
                    query,
                    ctx,
                    clock,
                    trace,
                    namespace=namespace,
                    tools=tools,
                    sql_allowed=has_structured_source and NL_TO_SQL_TOOL not in excluded_tools,
                    metric_allowed=metric_prefetch_allowed,
                    read_allowed=has_unstructured_source and READ_DOCUMENT_TOOL not in excluded_tools,
                    tool_context=tool_context,
                    speculate=speculate,
                    speculative=speculative,
                    early_guard=fast_path,
                    shacl_hook=shacl_hook,
                )
                if speculative:
                    trace.record(
                        "agentic_retrieval_stop",
                        "success",
                        clock.elapsed_ms(),
                        detail=str(StopReason.sufficiency_satisfied),
                    )
                    return await speculative[0]

            # 2. Run the initial (independent) Sub_Questions concurrently: each gets a
            # private forked sub-context (own seen_keys, own local branch queue) while the
            # shared BudgetClock enforces the aggregate step/fan-out caps across all of
            # them. Sub-contexts are merged back into ``ctx`` (re-deduped) in deterministic
            # sub-question order, so the gathered set matches sequential accumulation.
            last_stop = (
                StopReason.sufficiency_satisfied
                if skip_loop
                else await self._run_subquestions_parallel(
                    sub_questions,
                    ctx,
                    clock,
                    trace,
                    namespace=namespace,
                    excluded_tools=excluded_tools,
                    tool_context=tool_context,
                    tools=tools,
                    shacl_hook=shacl_hook,
                )
            )
            # options.keepSlowSql: last chance for a late prefetch SQL; then stop waiting.
            await take_pending_sql(ctx, trace, shacl_hook=shacl_hook)
        finally:
            if ctx.pending_sql is not None:
                ctx.pending_sql.cancel()

        # 3. Derive exactly one terminal stop reason and record it with the total
        # elapsed time.
        stop_reason = self._derive_stop_reason(clock, last_stop)
        trace.record(
            "agentic_retrieval_stop",
            "success",
            clock.elapsed_ms(),
            detail=str(stop_reason),
        )

        # 4. Await + incorporate the final semantic search launched above (bounded by
        # a deadline-aware timeout so it cannot eat the synthesis reserve), so the
        # answer is grounded in both the graph exploration and baseline semantic
        # retrieval. Recorded as a degraded source on failure; never raises. Already
        # done when the prefetch ran.
        if not prefetched:
            await self._finish_final_semantic_search(final_search, ctx, trace, clock)

        # 5. Synthesize once over the merged context and build the Tier3Result.
        return await self._synthesize_and_build(
            query,
            ctx,
            clock,
            trace,
            catalog_summary=catalog_summary,
            conversation_history=conversation_history,
            on_token=on_token,
            synth_max_tokens=token_cap(opts, "synthesizer"),
        )

    # ── entity routing (options.entityRouting) ─────────────────────────

    async def _route_named_terms(
        self,
        terms: list[str],
        ctx: AccumulatedContext,
        clock: BudgetClock,
        trace: TraceCollector,
        *,
        namespace: str,
    ) -> None:
        """Run find_documents once on the question's named terms, outside the step budget.

        The terms come from the decomposition call itself (no extra model round
        trip). The matches go onto the context (shared with every sub-question's
        fork, so each planner starts from them) and the mention chunks become
        evidence. Skipped — and traced — when there are no terms or no tool; a
        failure or timeout degrades to a planner that can still call the tool.
        """
        tool = self._registry.get(FIND_DOCUMENTS_TOOL)
        if tool is None or not terms:
            trace.record(
                "find_documents_preload",
                "skipped",
                clock.elapsed_ms(),
                detail="no find_documents tool" if tool is None else "no named terms in the question",
            )
            return
        start = time.perf_counter()
        try:
            result = await asyncio.wait_for(
                tool.invoke(namespace=namespace, terms=list(terms)),
                timeout=clock.tool_deadline_s(self._budget.per_tool_timeout_s),
            )
        except Exception as exc:  # noqa: BLE001 - routing must never raise
            ms = int((time.perf_counter() - start) * 1000)
            logger.warning(
                "agentic_find_documents_preload_failed",
                namespace=namespace,
                error=str(exc)[:200],
                error_type=type(exc).__name__,
            )
            trace.record(
                "find_documents_preload", "error", ms, detail=type(exc).__name__, tool_used=FIND_DOCUMENTS_TOOL
            )
            return
        ms = int((time.perf_counter() - start) * 1000)
        ctx.add(result)
        if result.degraded_reason:
            ctx.record_degraded(FIND_DOCUMENTS_TOOL, result.degraded_reason)
        matches = [i for i in result.items if isinstance(i, dict) and i.get("type") == "document_match"]
        ctx.add_document_matches(matches)
        trace.record(
            "find_documents_preload",
            "degraded" if result.degraded_reason else "success",
            ms,
            detail=f"terms={terms}; {result.detail}"[:1500],
            tool_used=FIND_DOCUMENTS_TOOL,
        )

    # ── evidence prefetch (options.prefetchMode) ───────────────────────

    async def _prefetch(
        self,
        query: str,
        ctx: AccumulatedContext,
        clock: BudgetClock,
        trace: TraceCollector,
        *,
        namespace: str,
        tools: Any,
        sql_allowed: bool,
        read_allowed: bool,
        tool_context: dict,
        metric_allowed: bool = False,
        speculate: Callable[[], Awaitable[Tier3Result]] | None = None,
        speculative: list[asyncio.Future] | None = None,
        early_guard: bool = False,
        shacl_hook: ShaclHook | None = None,
    ) -> bool:
        """Run the SQL writer on the whole question, fetch its governed metric and read the top documents, concurrently.

        All three start from what is already on the context (the routed name matches and
        the baseline semantic search), outside the step budget. The governed metric is
        fetched (``metric_lookup``) when Tier 1 would answer the whole question with one
        metric (exactly one match and nothing the metric cannot express), so the figure
        comes from its approved definition without spending a step. Then one sufficiency
        check: returns whether the loop should be skipped (the check's working answer
        is kept for synthesis either way). A failed SQL call or read just leaves
        less evidence; the one exception that propagates is an
        :class:`AccessDeniedError` from the SQL or the metric (as it does from the loop),
        after the other calls have been cancelled.

        ``options.fastPathSpeculation``: with ``speculate`` the answer is written
        while the check runs; on a passing check its task is appended to
        ``speculative`` (the caller returns it), otherwise it is cancelled. With
        ``early_guard`` a sufficiency guard that already holds the check back skips
        the check, and the loop starts at once.

        ``shacl_hook``: when set, the prefetched NL→SQL ``(rows, columns)`` are
        validated BEFORE accumulation — the SAME hook the main loop calls at
        :meth:`ReasoningController._run_loop`. This closes the Deep-Reasoning
        fast-path bypass: when the sufficiency check passes the main loop is
        skipped, so without this call the prefetched rows would reach synthesis
        without ever hitting SHACL row-validation. Records a ``shacl_validate``
        trace step (informational, always), withholds flagged rows when per-request
        blocking is on, and is fail-open — a hook error leaves the rows untouched.
        """
        # Resolve the governed-metric match once, up front. By Tier 1's rule a matched
        # metric answers the whole question on its own, so the SQL writer must not also
        # compute it: its number could differ from the metric's approved figure, which is
        # the deep-reasoning / standard-mode mismatch this is meant to remove. The metric
        # match reads only the metrics the caller's grant permits, as Tier 1's does, so a
        # metric the grant hides is no match and the SQL writer answers from the tables
        # the caller may read. A caller filtering through options.dimensions asked for a
        # slice the metric run as defined does not give; leave that to the SQL writer.
        metric_tool = tools.get(METRIC_LOOKUP_TOOL) if metric_allowed else None
        if metric_tool is not None and (tool_context.get("options") or {}).get("dimensions"):
            metric_tool = None
        metric_name = (
            await metric_tool.match_question(query, namespace, tool_context.get("profile"))
            if metric_tool is not None
            else ""
        )

        async def _sql() -> None:
            # A matched governed metric already answers the whole question (Tier 1's rule);
            # don't also compute it with nl_to_sql.
            tool = tools.get(NL_TO_SQL_TOOL) if sql_allowed and not metric_name else None
            if tool is None:
                return
            start = time.perf_counter()
            extra = {"accumulated_context": ctx, "sub_question": query} if getattr(tool, "wants_context", False) else {}
            timeout_s = clock.tool_deadline_s(self._budget.per_tool_timeout_s)
            call = tool.invoke(namespace=namespace, **tool_context, **extra, query=query)
            try:
                if (tool_context.get("options") or {}).get("keepSlowSql") is True:
                    # options.keepSlowSql: a call that outlives its timeout keeps running
                    # for the loop instead of being cancelled.
                    task = asyncio.ensure_future(call)
                    try:
                        done, _ = await asyncio.wait({task}, timeout=timeout_s)
                    except asyncio.CancelledError:
                        task.cancel()
                        raise
                    if not done:
                        ctx.pending_sql = PendingSql(task, query, start)
                        trace.record(
                            "prefetch_sql",
                            "pending",
                            int(timeout_s * 1000),
                            detail="still running; kept for the loop",
                            tool_used=NL_TO_SQL_TOOL,
                        )
                        return
                    result = task.result()
                else:
                    result = await asyncio.wait_for(call, timeout=timeout_s)
            except AccessDeniedError:
                raise
            except Exception as exc:  # noqa: BLE001 - prefetch must never raise
                ms = int((time.perf_counter() - start) * 1000)
                ctx.record_degraded(NL_TO_SQL_TOOL, type(exc).__name__)
                trace.record("prefetch_sql", "error", ms, detail=type(exc).__name__, tool_used=NL_TO_SQL_TOOL)
                return
            ms = int((time.perf_counter() - start) * 1000)
            # Validate the prefetched structured rows BEFORE accumulation, the
            # SAME hook the main loop calls (controller._run_loop). Without this the
            # Deep-Reasoning fast path (sufficiency check passes → main loop skipped)
            # would accumulate and synthesize over rows that never hit SHACL
            # row-validation, silently bypassing a shaclBlocking constraint and
            # diverging from Standard Tier-2. Records a ``shacl_validate`` step
            # (informational), withholds flagged rows when per-request blocking is
            # on, and is fail-open — a hook error leaves the rows untouched. A tool
            # that returned no rows/columns self-skips (the hook is not called).
            result = await _apply_shacl_hook(result, shacl_hook, trace, tool=NL_TO_SQL_TOOL, ctx=ctx)
            new_count = ctx.add(result)
            ctx.record_attempt(
                NL_TO_SQL_TOOL, {"query": query}, new_count, "succeeded", "prefetch on the whole question"
            )
            trace.record("prefetch_sql", "success", ms, detail=result.detail, tool_used=NL_TO_SQL_TOOL)

        async def _read() -> None:
            if read_allowed:
                await self._read_top_documents(
                    ctx,
                    clock,
                    trace,
                    namespace=namespace,
                    query=query,
                    k=_PREFETCH_READ_DOCS,
                    text_budget=_PREFETCH_TEXT_BUDGET,
                    tools=tools,
                    tool_context=tool_context,
                )

        async def _metric() -> None:
            if metric_tool is None or not metric_name:
                return
            name = metric_name
            start = time.perf_counter()
            try:
                result = await asyncio.wait_for(
                    metric_tool.invoke(namespace=namespace, **tool_context, metric=name),
                    timeout=clock.tool_deadline_s(self._budget.per_tool_timeout_s),
                )
            except AccessDeniedError:
                raise
            except Exception as exc:  # noqa: BLE001 - prefetch must never raise (Req 9.1)
                ms = int((time.perf_counter() - start) * 1000)
                ctx.record_degraded(METRIC_LOOKUP_TOOL, type(exc).__name__)
                trace.record("prefetch_metric", "error", ms, detail=type(exc).__name__, tool_used=METRIC_LOOKUP_TOOL)
                return
            ms = int((time.perf_counter() - start) * 1000)
            new_count = ctx.add(result)
            # The tool reports a failed run as a degraded result, not an exception.
            status = "degraded" if result.degraded_reason else "succeeded"
            if result.degraded_reason:
                ctx.record_degraded(METRIC_LOOKUP_TOOL, result.degraded_reason)
            ctx.record_attempt(
                METRIC_LOOKUP_TOOL, {"metric": name}, new_count, status, "prefetch of the matched governed metric"
            )
            trace.record(
                "prefetch_metric",
                status if result.degraded_reason else "success",
                ms,
                detail=result.detail,
                tool_used=METRIC_LOOKUP_TOOL,
            )

        metric_task = asyncio.ensure_future(_metric())
        tasks = [asyncio.ensure_future(_sql()), metric_task, asyncio.ensure_future(_read())]
        try:
            await asyncio.gather(*tasks)
        except AccessDeniedError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # Named after the call that was denied, the SQL or the governed metric.
            metric_denied = (
                metric_task.done()
                and not metric_task.cancelled()
                and isinstance(metric_task.exception(), AccessDeniedError)
            )
            step, tool_used = (
                ("prefetch_metric", METRIC_LOOKUP_TOOL) if metric_denied else ("prefetch_sql", NL_TO_SQL_TOOL)
            )
            trace.record(step, "error", clock.elapsed_ms(), detail="AccessDeniedError", tool_used=tool_used)
            raise
        early = insufficiency_reason(ctx) if early_guard else ""
        if early:
            trace.record("sufficiency_guard", "success", clock.elapsed_ms(), detail=early[:300])
            trace.record("prefetch_done", "success", clock.elapsed_ms(), detail="guard held; running the loop")
            return False
        spec_task = asyncio.ensure_future(speculate()) if speculate is not None else None
        # options.sqlResultCheck: check the SQL result alongside the "enough?" call.
        check_task = (
            asyncio.ensure_future(self._controller.check_sql_result(query, ctx))
            if (tool_context.get("options") or {}).get("sqlResultCheck") is True and sql_allowed and ctx.last_sql
            else None
        )
        try:
            sufficient, working_answer = await self._controller.assess(SubQuestion(text=query), ctx)
            if working_answer:
                ctx.set_working_answer(query, working_answer)
            reason = insufficiency_reason(ctx) if sufficient else ""
            if reason:
                sufficient = False
                trace.record("sufficiency_guard", "success", clock.elapsed_ms(), detail=reason[:300])
            # The stop-signal confidence bar, after the guards. A controller without
            # the gate (older or fake ones) leaves the decision unchanged.
            gate = getattr(self._controller, "prefetch_gate", None)
            if callable(gate):
                sufficient = gate(sufficient, ctx, trace, clock, guard_held=bool(reason))
            if check_task is not None and not sufficient:
                # The loop runs anyway; the check only matters for a result about to be accepted.
                check_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await check_task
                check_task = None
            problem = (await check_task) if check_task is not None else ""
            if problem and await self._revise_prefetch_sql(
                problem,
                query,
                ctx,
                clock,
                trace,
                namespace=namespace,
                tools=tools,
                tool_context=tool_context,
                shacl_hook=shacl_hook,
            ):
                # The working answer and the speculative answer were written from the
                # rejected rows.
                ctx.working_answers = [e for e in ctx.working_answers if e.get("question") != query]
                if spec_task is not None:
                    spec_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await spec_task
                    spec_task = None
        except BaseException:
            for task in (spec_task, check_task):
                if task is not None:
                    task.cancel()
            raise
        trace.record(
            "prefetch_done",
            "success",
            clock.elapsed_ms(),
            detail="sufficient; loop skipped" if sufficient else "not sufficient; running the loop",
        )
        if spec_task is not None:
            if sufficient and speculative is not None:
                speculative.append(spec_task)
            else:
                spec_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await spec_task
        return sufficient

    async def _revise_prefetch_sql(
        self,
        problem: str,
        query: str,
        ctx: AccumulatedContext,
        clock: BudgetClock,
        trace: TraceCollector,
        *,
        namespace: str,
        tools: Any,
        tool_context: dict,
        shacl_hook: ShaclHook | None = None,
    ) -> bool:
        """Rewrite the prefetch SQL once for a defect the result check named (options.sqlResultCheck).

        The previous SQL, its rows and ``problem`` go to the writer through the
        ``revise`` input (options.sqlRevision). When the new query returns rows they
        REPLACE the rejected ones (and its SQL replaces the rejected SQL in the log);
        otherwise the old rows stay. The new rows go through ``shacl_hook`` first,
        as every other SQL result does, so a row that blocking withholds never
        replaces the checked ones. Returns whether the rows were replaced. Raises
        only an SQL :class:`AccessDeniedError`, as the first prefetch call does.
        """
        # The check's reason was written from the SQL and its rows, and the trace goes back
        # to every caller: only a caller who may see the schema gets the reason itself.
        detail = f"flagged: {problem[:300]}" if ctx.schema_visible else "flagged"
        trace.record("sql_result_check", "success", clock.elapsed_ms(), detail=detail)
        tool = tools.get(NL_TO_SQL_TOOL)
        timeout_s = clock.tool_deadline_s(self._budget.per_tool_timeout_s)
        if tool is None or timeout_s < _SQL_REVISE_MIN_TIME_S:
            trace.record("sql_result_revise", "skipped", clock.elapsed_ms(), detail="no time or no SQL tool")
            return False
        old_sql = (ctx.last_sql or {}).get("sql")
        extra = {"sub_question": query} if getattr(tool, "wants_context", False) else {}
        start = time.perf_counter()
        try:
            result = await asyncio.wait_for(
                tool.invoke(
                    namespace=namespace, **tool_context, **extra, query=query, accumulated_context=ctx, revise=problem
                ),
                timeout=timeout_s,
            )
        except AccessDeniedError:
            raise
        except Exception as exc:  # noqa: BLE001 - prefetch must never raise
            ms = int((time.perf_counter() - start) * 1000)
            trace.record("sql_result_revise", "error", ms, detail=type(exc).__name__, tool_used=NL_TO_SQL_TOOL)
            return False
        ms = int((time.perf_counter() - start) * 1000)
        result = await _apply_shacl_hook(result, shacl_hook, trace, tool=NL_TO_SQL_TOOL, ctx=ctx)
        if not result.rows:
            trace.record("sql_result_revise", "success", ms, detail=f"no rows; kept the first result. {result.detail}")
            return False
        ctx.replace_rows(result)
        if old_sql and old_sql != (ctx.last_sql or {}).get("sql") and old_sql in ctx.sql_log:
            ctx.sql_log.remove(old_sql)
        ctx.record_attempt(
            NL_TO_SQL_TOOL, {"query": query}, len(ctx.rows), "succeeded", "revised after the result check"
        )
        trace.record("sql_result_revise", "success", ms, detail=result.detail, tool_used=NL_TO_SQL_TOOL)
        return True

    # ── reading the best-supported documents (prefetch) ────────────────

    async def _read_top_documents(
        self,
        ctx: AccumulatedContext,
        clock: BudgetClock,
        trace: TraceCollector,
        *,
        namespace: str,
        query: str,
        k: int,
        text_budget: int,
        tools: Any,
        tool_context: dict,
    ) -> None:
        """Read the top-``k`` unread source documents into the context (prefetch).

        Runs after the baseline semantic search (and the routed name matches), so it
        ranks everything gathered so far with :func:`rank_source_documents`. The
        reads run concurrently, through this request's read_document tool (anchored
        on each document's own retrieved chunks when the request offers the
        anchored variant, else from the start), so they carry the same namespace
        scoping. Bounded twice: by the wall
        clock left before the synthesis reserve (skipped cleanly when there is
        none), and by ``text_budget`` characters of full-document text — windows
        already read count against it, and the remainder is allotted to the
        documents in rank order. Finally the full-document windows are moved to the
        FRONT of the context, in document-rank order, so the assess call and the
        synthesizer read them before the short chunks. Never raises.
        """
        tool = tools.get(READ_DOCUMENT_TOOL)
        if tool is None:
            trace.record(
                "prefetch_read_documents", "skipped", clock.elapsed_ms(), detail="read_document not registered"
            )
            return
        anchored = getattr(tool, "wants_context", False) is True

        ranked = rank_source_documents(ctx.chunks)
        targets = [d for d in ranked if not d.read][:k]
        if not targets:
            trace.record("prefetch_read_documents", "skipped", clock.elapsed_ms(), detail="no unread source documents")
            return
        usable_s = clock.remaining_s() - self._budget.synthesis_reserve_s
        if usable_s < _PREFETCH_MIN_TIME_S:
            trace.record(
                "prefetch_read_documents",
                "skipped",
                clock.elapsed_ms(),
                detail=f"no time left before the synthesis reserve ({usable_s:.1f}s usable)",
            )
            return

        already = sum(len(c.text or "") for c in ctx.chunks if (c.chunk_id or "").startswith(DOCUMENT_CHUNK_PREFIX))
        left = text_budget - already
        plan: list[tuple[Any, int]] = []
        for doc in targets:
            size = min(self._default_read_window(tool, tool_context), left)
            if size < _PREFETCH_MIN_WINDOW:
                break
            plan.append((doc, size))
            left -= size
        if not plan:
            trace.record(
                "prefetch_read_documents",
                "skipped",
                clock.elapsed_ms(),
                detail=f"full-document text budget spent ({already} of {text_budget} chars already read)",
            )
            return

        async def _read(doc: Any, size: int) -> ToolResult:
            # Pass BOTH the key and the doc_id when a document carries both: the key
            # reads it directly in the common case, while the doc_id lets the tool
            # bind to the right source when the key is shared by two document
            # sources (an ambiguous bare key is otherwise refused and never read).
            inputs: dict[str, Any] = {"max_chars": size}
            if doc.source_key:
                inputs["source_key"] = doc.source_key
            if doc.doc_id:
                inputs["doc_id"] = doc.doc_id
            extra = {"accumulated_context": ctx, "sub_question": query} if anchored else {"offset": 0}
            return await tool.invoke(namespace=namespace, **tool_context, **extra, **inputs)

        start = time.perf_counter()
        timeout_s = clock.tool_deadline_s(self._budget.per_tool_timeout_s)
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(_read(doc, size) for doc, size in plan), return_exceptions=True),
                timeout=timeout_s,
            )
        except TimeoutError:
            ms = int((time.perf_counter() - start) * 1000)
            logger.warning("agentic_prefetch_read_timeout", documents=len(plan))
            trace.record("prefetch_read_documents", "timeout", ms, detail=f"{len(plan)} read(s) after {timeout_s:.1f}s")
            return
        ms = int((time.perf_counter() - start) * 1000)

        outcomes: list[str] = []
        read_keys: list[str] = []
        for (doc, _), result in zip(plan, results, strict=True):
            ref = doc.source_key or doc.doc_id
            if not isinstance(result, BaseException) and result.degraded_reason:
                ctx.record_degraded(READ_DOCUMENT_TOOL, result.degraded_reason)
            if isinstance(result, BaseException) or not getattr(result, "chunks", ()):
                reason = type(result).__name__ if isinstance(result, BaseException) else result.detail
                outcomes.append(f"{ref[:100]}: not read ({str(reason)[:80]})")
                continue
            ctx.add(result)
            read_keys.extend(c.source_doc for c in result.chunks)
            outcomes.append(f"{ref[:100]}: {result.detail.split(': ', 1)[-1][:120]}")

        self._front_load_document_windows(ctx, [d.source_key for d in ranked] + read_keys)
        logger.info("agentic_prefetch_read", attempted=len(plan), read=len(read_keys))
        trace.record(
            "prefetch_read_documents",
            "success" if read_keys else "error",
            ms,
            detail="; ".join(outcomes)[:1500],
            tool_used=READ_DOCUMENT_TOOL,
        )

    @staticmethod
    def _default_read_window(tool: Any, tool_context: dict) -> int:
        """The window size the read tool would use by default for this request."""
        sizer = getattr(tool, "window_size", None)
        if callable(sizer):
            return int(sizer(None, tool_context.get("options")))
        return DEFAULT_MAX_CHARS

    @staticmethod
    def _front_load_document_windows(ctx: AccumulatedContext, key_order: list[str]) -> None:
        """Move full-document windows to the front of ``ctx.chunks``, in document-rank order.

        Stable within a document (window order preserved); every other chunk keeps
        its relative order after them. Only the order changes — nothing is dropped.
        """
        rank = {}
        for key in key_order:
            if key and key not in rank:
                rank[key] = len(rank)
        windows = [c for c in ctx.chunks if (c.chunk_id or "").startswith(DOCUMENT_CHUNK_PREFIX)]
        others = [c for c in ctx.chunks if not (c.chunk_id or "").startswith(DOCUMENT_CHUNK_PREFIX)]
        windows.sort(key=lambda c: rank.get(c.source_doc, len(rank)))
        ctx.chunks[:] = windows + others

    # ── ontology preload (options.ontologyLookupMode) ──────────────────

    async def _preload_ontology(
        self, tool: Any, namespace: str, clock: BudgetClock, trace: TraceCollector
    ) -> Ontology | None:
        """Resolve the ontology once, outside the step budget (``ontologyLookupMode=preload``).

        Invokes the ontology lookup tool directly under the deadline-aware per-tool
        timeout and returns the resolved :class:`Ontology` (possibly empty), or
        ``None`` on a timeout / failure, in which case the planner simply runs
        without one — the same as a namespace whose lookup failed. Never raises.
        """
        from .tools.ontology_tool import ontology_from_result

        start = time.perf_counter()
        try:
            result = await asyncio.wait_for(
                tool.invoke(namespace=namespace),
                timeout=clock.tool_deadline_s(self._budget.per_tool_timeout_s),
            )
        except Exception as exc:  # noqa: BLE001 - preload must never raise
            ms = int((time.perf_counter() - start) * 1000)
            logger.warning("agentic_ontology_preload_failed", error_type=type(exc).__name__)
            trace.record("ontology_preload", "error", ms, detail=type(exc).__name__, tool_used=ONTOLOGY_LOOKUP_TOOL)
            return None
        ms = int((time.perf_counter() - start) * 1000)
        ontology = ontology_from_result(result)
        status = "success" if ontology is not None else "error"
        trace.record("ontology_preload", status, ms, detail=result.detail, tool_used=ONTOLOGY_LOOKUP_TOOL)
        return ontology

    async def _run_subquestions_parallel(
        self,
        sub_questions: list[SubQuestion],
        ctx: AccumulatedContext,
        clock: BudgetClock,
        trace: TraceCollector,
        *,
        namespace: str,
        excluded_tools: frozenset[str] = frozenset(),
        tool_context: dict | None = None,
        tools: Any | None = None,
        shacl_hook: ShaclHook | None = None,
    ) -> StopReason | None:
        """Run the initial Sub_Questions concurrently, merging results back.

        Each Sub_Question runs in its own forked sub-context (private ``seen_keys``
        so a sibling's overlapping retrieval cannot spoof its ``no_new_information``
        signal) with its own local branch queue (surfaced Exploration_Branches stay
        within their parent Sub_Question). The single shared :class:`BudgetClock` is
        passed to every loop, so the aggregate step and fan-out caps hold across all
        of them (its counters increment atomically — no ``await`` between the check
        and the increment). Forked contexts are merged back into ``ctx`` in
        deterministic Sub_Question order, re-running dedup so the gathered set equals
        sequential accumulation. Returns the last per-Sub_Question stop reason for
        the session-level stop derivation. A single Sub_Question runs inline (no
        fan-out overhead).
        """

        async def _run_one(sq_index: int, sub_question: SubQuestion) -> tuple[AccumulatedContext, StopReason | None]:
            sub_ctx = ctx.fork()
            local_queue: deque[SubQuestion] = deque([sub_question])
            last: StopReason | None = None
            # Loop 0 is the sub-question itself; loop n is its n-th exploration branch
            # (the stop-signal telemetry keys its records by both indexes).
            loop_index = 0
            # Drain this Sub_Question and any branches it surfaces, under the shared
            # aggregate budget (the clock is global; expiry/step caps stop all loops).
            while local_queue and not clock.expired():
                item = local_queue.popleft()
                last = await self._controller.run_one_loop(
                    item,
                    sub_ctx,
                    tools if tools is not None else self._registry,
                    clock,
                    local_queue,
                    trace,
                    namespace=namespace,
                    excluded_tools=excluded_tools,
                    tool_context=tool_context,
                    sq_index=sq_index,
                    loop_index=loop_index,
                    shacl_hook=shacl_hook,
                )
                loop_index += 1
            return sub_ctx, last

        if not sub_questions:
            return None
        if len(sub_questions) == 1:
            sub_ctx, last = await _run_one(0, sub_questions[0])
            ctx.merge(sub_ctx)
            return last

        results = await asyncio.gather(*(_run_one(i, sq) for i, sq in enumerate(sub_questions)))
        # Merge in deterministic Sub_Question order (not completion order) so dedup
        # and the accumulated set are reproducible run to run.
        last_stop: StopReason | None = None
        for sub_ctx, last in results:
            ctx.merge(sub_ctx)
            if last is not None:
                last_stop = last
        return last_stop

    # ── guaranteed final semantic search (graph exploration + semantic) ─

    # The graphrag chunk-based semantic retriever the final search prefers, with a
    # vector-search fallback when the strategy tool is not registered.
    _SEMANTIC_STRATEGY_TOOL = "strategy:chunk_based_semantic"
    _VECTOR_TOOL = "vector_search"

    def _start_final_semantic_search(
        self,
        query: str,
        namespace: str,
        clock: BudgetClock,
        *,
        embedding: list[float] | None,
    ) -> _FinalSearch | None:
        """Launch the guaranteed final semantic search as a background task.

        Resolves the graphrag ``strategy:chunk_based_semantic`` retriever (falling
        back to the vector tool), starts its invocation as an ``asyncio.Task`` so
        its I/O overlaps decompose + the reasoning loop, and returns a
        :class:`_FinalSearch` handle for :meth:`_finish_final_semantic_search` to
        await and incorporate after the loop. The search runs over the ORIGINAL
        query and reads nothing from the accumulated context, so overlapping it is
        safe (its chunks are merged, and deduped, only at finish time). Returns
        ``None`` when the final search is disabled or no semantic tool is
        registered (the finish step then records the appropriate trace).

        Args:
            query: The original request query the semantic search runs over.
            namespace: The request namespace the search is scoped to.
            clock: The session budget clock (its deadline-aware timeout bounds the
                invocation so it cannot eat the synthesis reserve).
            embedding: Optional precomputed query embedding handed to the vector
                fallback to avoid a redundant embed call.
        """
        if not self._final_semantic_search:
            return None
        tool = self._registry.get(self._SEMANTIC_STRATEGY_TOOL) or self._registry.get(self._VECTOR_TOOL)
        if tool is None:
            return _FinalSearch(tool=None, task=None, start=0.0)

        inputs: dict[str, Any] = {"query": query}
        if embedding is not None and tool.name == self._VECTOR_TOOL:
            inputs["embedding"] = embedding

        start = time.perf_counter()
        # Bound the invocation by the deadline-aware timeout captured at LAUNCH:
        # even overlapped, the final search must not run past the budget minus the
        # synthesis reserve. asyncio.wait_for wraps the coroutine in a task, so the
        # tool I/O proceeds concurrently with the loop we return to.
        timeout_s = clock.tool_deadline_s(self._budget.per_tool_timeout_s)
        task = asyncio.ensure_future(asyncio.wait_for(tool.invoke(namespace=namespace, **inputs), timeout=timeout_s))
        return _FinalSearch(tool=tool, task=task, start=start)

    async def _finish_final_semantic_search(
        self,
        final_search: _FinalSearch | None,
        ctx: AccumulatedContext,
        trace: TraceCollector,
        clock: BudgetClock,
    ) -> None:
        """Await the final search and incorporate its result (never raises).

        Merges the search's chunks into the accumulated context and records the
        trace step after the loop, so dedup (``ctx.add``) and trace ordering are
        deterministic; only the tool I/O latency overlaps the loop. A missing tool or
        disabled search records a ``skipped`` step; a timeout or error records a
        degraded source. The awaited task was already bounded by the
        deadline-aware timeout at launch.
        """
        if final_search is None:
            if self._final_semantic_search:
                trace.record(
                    "agentic_final_semantic_search", "skipped", clock.elapsed_ms(), detail="final search disabled"
                )
            return
        if final_search.task is None:
            trace.record(
                "agentic_final_semantic_search",
                "skipped",
                clock.elapsed_ms(),
                detail="no semantic retrieval tool registered",
            )
            return

        tool = final_search.tool
        try:
            result = await final_search.task
            ms = int((time.perf_counter() - final_search.start) * 1000)
            ctx.add(result)
            result_degraded_reason = getattr(result, "degraded_reason", "")
            if result_degraded_reason:
                ctx.record_degraded(tool.name, result_degraded_reason)
            trace.record(
                "agentic_final_semantic_search",
                "degraded" if result_degraded_reason else "succeeded",
                ms,
                detail=result.detail,
                tool_used=tool.name,
            )
        except TimeoutError:
            ms = int((time.perf_counter() - final_search.start) * 1000)
            logger.warning("agentic_final_semantic_timeout", tool=getattr(tool, "name", "?"))
            ctx.record_degraded(tool.name, "timeout")
            trace.record(
                "agentic_final_semantic_search", "timeout", ms, detail=f"{tool.name} timeout", tool_used=tool.name
            )
        except Exception as exc:  # noqa: BLE001 - final search must never raise out
            ms = int((time.perf_counter() - final_search.start) * 1000)
            logger.warning(
                "agentic_final_semantic_error",
                tool=getattr(tool, "name", "?"),
                error=str(exc),
                error_type=type(exc).__name__,
            )
            ctx.record_degraded(tool.name, "error")
            trace.record("agentic_final_semantic_search", "error", ms, detail=f"{tool.name} error", tool_used=tool.name)

    def _derive_stop_reason(self, clock: BudgetClock, last_stop: StopReason | None) -> StopReason:
        """Derive the single session-level stop reason from the enum.

        Precedence: the wall-clock Time_Budget outranks the aggregate step cap,
        which outranks a drained queue. Otherwise the per-Sub_Question outcome
        (a positive Sufficiency_Check or no-new-information) is reported when one
        was produced, otherwise ``queue_drained``.
        """
        if clock.expired():
            return StopReason.time_budget_expired
        if clock.steps_consumed >= self._budget.max_steps:
            return StopReason.max_steps_reached
        return last_stop or StopReason.queue_drained

    async def _synthesize_and_build(
        self,
        query: str,
        ctx: AccumulatedContext,
        clock: BudgetClock,
        trace: TraceCollector,
        *,
        catalog_summary: list[dict[str, Any]] | None,
        conversation_history: list[dict[str, str]] | None,
        on_token: OnTokenCallback | None,
        synth_max_tokens: int | None = None,
    ) -> Tier3Result:
        """Synthesize once over ``ctx`` and assemble the partial-aware Tier3Result.

        Computes the ``partial`` flag (time-budget expiry, any degraded source, or
        no context gathered), handles the all-tools-failed / no-context case by
        returning no Best_Effort_Answer, runs the single guardrailed synthesis call
        otherwise, and maps the outcome onto a :class:`Tier3Result`.
        """
        degraded = list(ctx.degraded_sources)
        # Structured rows count as context: a namespace answered purely by NL→SQL /
        # metric tools has no chunks or entities but is NOT a no-context case.
        no_context = not ctx.chunks and not ctx.entities and not ctx.rows

        # Bound the answer prompt's document context (synth_max_context_chars). Under
        # the budget nothing changes; over it the trim is traced and logged, and the
        # response's supporting content is what the answer was actually given.
        prompt_chunks, left_out = fit_chunks_to_budget(ctx.chunks, synth_max_context_chars())
        if left_out:
            detail = (
                f"kept {len(prompt_chunks)} of {len(ctx.chunks)} chunks within "
                f"{synth_max_context_chars():,} prompt characters; {left_out} left out"
            )
            trace.record("synthesis_context_capped", "capped", clock.elapsed_ms(), detail=detail)
            logger.warning(
                "agentic_synthesis_context_capped", kept=len(prompt_chunks), left_out=left_out, total=len(ctx.chunks)
            )

        # With a retrieval guardrail configured the synthesizer screens only the first
        # `max_screened_chunks` chunks (see Synthesizer._screen_context); any beyond the
        # cap are dropped unscreened and unrendered. Trace the drop — it is otherwise
        # silent — mirroring synthesis_context_capped above. The cap is read at the
        # synthesizer's build time, so use its value, not a fresh env read.
        screen_cap = getattr(self._synthesizer, "_max_screened_chunks", None)
        screened_chunks = [] if self._synthesize_working_answer_only else prompt_chunks
        if self._chunk_screener is not None and screen_cap is not None and len(screened_chunks) > screen_cap:
            dropped = len(screened_chunks) - screen_cap
            detail = f"screened first {screen_cap} of {len(screened_chunks)} chunks; {dropped} dropped unscreened"
            trace.record("synthesis_screen_capped", "capped", clock.elapsed_ms(), detail=detail)
            logger.warning(
                "agentic_synthesis_screen_capped", screened=screen_cap, dropped=dropped, total=len(screened_chunks)
            )

        # Query artifacts the loop executed (#1166): the LAST SQL and LAST SPARQL
        # the structured tools ran, mirroring Standard mode's single queryUsed /
        # sparqlGenerated. Empty when no structured tool ran (document/graph-only
        # answer), leaving both None. Threaded through every _build_result exit
        # that carries a synthesized answer; the no-source (Req 9.7) and
        # guardrail-blocked (Req 8.3) exits return an empty answer and so leave
        # the artifacts unset by design.
        sql_used, sparql_used = _last_executed_queries(ctx)

        # Req 9.7: every Tool invocation failed AND no context was gathered. Return
        # a partial result with NO Best_Effort_Answer and indicate that no source
        # succeeded — do NOT call the Synthesizer (there is nothing to synthesize).
        if no_context and degraded:
            trace.record(
                "llm_synthesize",
                "skipped",
                clock.elapsed_ms(),
                detail="no source succeeded; no context retrieved",
                tool_used="bedrock",
            )
            return self._build_result(
                synthesized_answer="",
                confidence=0.0,
                supporting_content=(),
                graph_context=(),
                guardrail_blocked=False,
                trace=trace,
                degraded=degraded,
                partial=True,
            )

        # The planner's working answer is written from UNSCREENED documents (its
        # assess view hands the model raw chunk snippets) and is both rendered to
        # synthesis as system-controlled text and returned verbatim as the fallback
        # answer on a synthesis timeout. Screen it with the same retrieval guardrail
        # as the retrieved chunks BEFORE either use, so text a guardrail-blocked
        # chunk carried cannot reach the answer prompt or become the answer through
        # it. Fail-closed (see _screen_working_answer): a block, a timeout or a
        # screener error drops it.
        working_answer, screen_reason = await self._screen_working_answer(ctx.working_answer, clock, trace)
        # A timeout or error means the guardrail was unreachable and a legitimate
        # working answer was dropped fail-closed — a degradation the caller must see
        # (marks the result partial and explains an empty timeout fallback). An
        # intervention is a genuine content block, not a degradation.
        if screen_reason in ("timeout", "error"):
            degraded.append({"source": "agentic_working_answer", "reason": f"screen_{screen_reason}"})

        # Single guardrailed synthesis over the accumulated context (Req 8.1).
        # Instrumentation: record the carried grounded best-guess handed to the
        # synthesizer so it can be compared against the final synthesized answer
        # (measuring how often synthesis refines/corrects the agent's interim guess).
        if working_answer:
            # Written by the planner from rows (and, with sqlRevision, their SQL): for a
            # caller who may not see the schema the trace keeps only its length, as the
            # sql_result_check step keeps only "flagged".
            if ctx.schema_visible or not ctx.rows:
                detail = working_answer[:2000]
            else:
                detail = f"{len(working_answer)} chars (withheld: written from structured rows)"
            trace.record("agentic_working_answer", "success", clock.elapsed_ms(), detail=detail)

        # Citations to return if synthesis times out or raises below. With no
        # retrieval guardrail there is nothing to screen, so the fallback can cite
        # the context the synthesizer was given (``prompt_chunks`` / ``ctx.entities``),
        # as it did before screening was added — otherwise a synthesis timeout or
        # error silently dropped every citation. With a screener, synthesis never
        # produced a screened set on these paths, so returning the pre-screening
        # context would put back exactly the text the screener removes; cite nothing
        # (fail-closed).
        if self._chunk_screener is None:
            fallback_support = self._supporting_content_with_drops(ctx, prompt_chunks)[0]
            fallback_graph = self._graph_context_from(ctx.entities)
        else:
            fallback_support, fallback_graph = (), ()
        try:
            # Bound synthesis by the wall-clock actually left. synthesis_reserve_s
            # only SHRINKS tool timeouts (budget.tool_deadline_s) — it reserves a
            # slice but never bounded the synthesis call itself, so a slow LLM ran
            # unbounded past the Time_Budget and pushed total wall time into the
            # AgentCore invocation ceiling (~131s), where the endpoint returns HTTP
            # 200 with an EMPTY envelope and the answer is lost entirely. Measured on
            # the SEC-10-Q eval: p50 96.9s / p90 117.2s / max 131.8s, with the 131.8s
            # query coming back empty. Floored so a session that has already overrun
            # still gets a real attempt rather than an instant timeout.
            synthesis = await asyncio.wait_for(
                self._synthesize(
                    query,
                    ctx,
                    prompt_chunks,
                    working_answer=working_answer,
                    catalog_summary=catalog_summary,
                    conversation_history=conversation_history,
                    on_token=on_token,
                    synth_max_tokens=synth_max_tokens,
                ),
                timeout=max(_MIN_SYNTHESIS_TIMEOUT_S, clock.remaining_s() + self._budget.synthesis_reserve_s),
            )
        except TimeoutError:
            # The loop's grounded working answer is a strictly better degraded result
            # than an empty string: it is derived from the same retrieved context the
            # synthesizer would have summarized, and it has already been screened.
            # Synthesis never produced a screened chunk/entity set; with a screener
            # configured no citations are returned (returning the pre-screening
            # context would put back exactly the text the screener keeps out), but
            # with no screener the gathered context is cited as before (fallback_*).
            logger.warning(
                "agentic_synthesis_timeout",
                elapsed_ms=clock.elapsed_ms(),
                had_working_answer=bool(working_answer),
            )
            trace.record(
                "llm_synthesize",
                "error",
                clock.elapsed_ms(),
                detail={"error": "TimeoutError", "fallback": "working_answer" if working_answer else "empty"},
                tool_used="bedrock",
            )
            return self._build_result(
                synthesized_answer=working_answer or "",
                confidence=0.3 if working_answer else 0.0,
                supporting_content=fallback_support,
                graph_context=fallback_graph,
                guardrail_blocked=False,
                trace=trace,
                degraded=degraded,
                partial=True,
                query_used=sql_used,
                sparql_generated=sparql_used,
            )
        except Exception as exc:  # noqa: BLE001 - synthesis failure must not raise out
            # Req 8.6: synthesizer raised → partial, empty answer, confidence 0.0,
            # trace the failure. As on the timeout exit, citations follow the screener:
            # none with a screener (no screened set was produced), the gathered
            # context with no screener (fallback_*).
            logger.error(
                "agentic_synthesis_failure",
                error_type=type(exc).__name__,
                exc_info=True,
            )
            trace.record(
                "llm_synthesize",
                "error",
                clock.elapsed_ms(),
                detail=client_error_detail(exc),
                tool_used="bedrock",
            )
            return self._build_result(
                synthesized_answer="",
                confidence=0.0,
                supporting_content=fallback_support,
                graph_context=fallback_graph,
                guardrail_blocked=False,
                trace=trace,
                degraded=degraded,
                partial=True,
                query_used=sql_used,
                sparql_generated=sparql_used,
            )

        # Deep reasoning can queue dozens of chunks past the per-chunk screen
        # timeout, so the synthesizer can screen EVERY chunk out and return its
        # no-context sentinel ("No verified context available for this query.") as a
        # normal, non-partial answer. When that happens with chunks actually gathered
        # (and no entities or rows survived to synthesis), a screened working answer
        # is a strictly better degraded result than the canned text; either way the
        # result is partial and records why. No citations are returned — nothing
        # survived screening — which keeps the path fail-closed.
        if bool(ctx.chunks) and not synthesis.prompt_chunks and not synthesis.graph_entities and not ctx.rows:
            degraded.append({"source": "agentic_synthesis_context", "reason": "all_chunks_screened_out"})
            trace.record(
                "llm_synthesize",
                "degraded",
                synthesis.duration_ms,
                detail=(
                    "all gathered context screened out; "
                    + ("fell back to screened working answer" if working_answer else "no working answer")
                ),
                tool_used="bedrock",
            )
            return self._build_result(
                synthesized_answer=working_answer or synthesis.answer,
                confidence=0.3 if working_answer else 0.0,
                supporting_content=(),
                graph_context=(),
                guardrail_blocked=False,
                trace=trace,
                degraded=degraded,
                partial=True,
                query_used=sql_used,
                sparql_generated=sparql_used,
            )

        # Cite exactly what the screener allowed into the prompt, as the standard
        # path does (knowledge_retriever uses synthesis.prompt_chunks /
        # synthesis.graph_entities): a chunk or graph statement the retrieval
        # guardrail dropped is left out of supportingContent and graphContext, not
        # only out of the prompt.
        supporting_content, graph_only_chunks, anonymous_chunks = self._supporting_content_with_drops(
            ctx, list(synthesis.prompt_chunks)
        )
        graph_context = self._graph_context_from(synthesis.graph_entities)
        if graph_only_chunks or anonymous_chunks:
            detail = (
                f"{len(supporting_content)} document citation(s); "
                f"{graph_only_chunks} graph-only statement chunk(s) surfaced as graph context; "
                f"{anonymous_chunks} chunk(s) dropped with neither document nor graph provenance"
            )
            logger.info(
                "agentic_supporting_content_filtered",
                citations=len(supporting_content),
                graph_only_chunks=graph_only_chunks,
                anonymous_chunks=anonymous_chunks,
            )
            # Only the unattributable chunks are a degradation: a graph statement
            # legitimately has no document to cite and is represented in graphContext.
            trace.record(
                "agentic_supporting_content",
                "degraded" if anonymous_chunks else "succeeded",
                clock.elapsed_ms(),
                detail=detail,
            )
            if anonymous_chunks:
                degraded.append(
                    {
                        "source": "agentic_supporting_content",
                        "reason": "missing_document_provenance",
                        "detail": detail,
                    }
                )

        # Partial on time-budget expiry, any degraded source, or no context gathered.
        partial = clock.expired() or bool(degraded) or no_context

        # Req 8.3: a guardrail block excludes the blocked content from the answer.
        if synthesis.guardrail_blocked:
            trace.record(
                "llm_synthesize",
                "success",
                synthesis.duration_ms,
                detail="guardrail_blocked",
                tool_used="bedrock",
            )
            return self._build_result(
                synthesized_answer="",
                confidence=0.0,
                supporting_content=supporting_content,
                graph_context=graph_context,
                guardrail_blocked=True,
                trace=trace,
                degraded=degraded,
                partial=partial,
            )

        # A successful call that returns no usable answer is treated as a
        # synthesis failure — partial, empty answer, confidence 0.0, traced.
        if not synthesis.answer or not synthesis.answer.strip():
            trace.record(
                "llm_synthesize",
                "error",
                synthesis.duration_ms,
                detail="synthesis returned no answer",
                tool_used="bedrock",
            )
            return self._build_result(
                synthesized_answer="",
                confidence=0.0,
                supporting_content=supporting_content,
                graph_context=graph_context,
                guardrail_blocked=False,
                trace=trace,
                degraded=degraded,
                partial=True,
                query_used=sql_used,
                sparql_generated=sparql_used,
            )

        trace.record("llm_synthesize", "success", synthesis.duration_ms, tool_used="bedrock")
        return self._build_result(
            synthesized_answer=synthesis.answer,
            confidence=min(1.0, max(0.0, synthesis.confidence)),
            supporting_content=supporting_content,
            graph_context=graph_context,
            guardrail_blocked=False,
            trace=trace,
            degraded=degraded,
            partial=partial,
            query_used=sql_used,
            sparql_generated=sparql_used,
            could_not_answer=synthesis.could_not_answer,
            insufficient_context=synthesis.insufficient_context,
        )

    async def _synthesize(
        self,
        query: str,
        ctx: AccumulatedContext,
        prompt_chunks: list[ChunkResult],
        *,
        working_answer: str,
        catalog_summary: list[dict[str, Any]] | None,
        conversation_history: list[dict[str, str]] | None,
        on_token: OnTokenCallback | None,
        synth_max_tokens: int | None = None,
    ) -> SynthesisResult:
        """Run the single Synthesizer call over the accumulated context.

        Streams when an ``on_token`` callback is supplied and the Synthesizer
        supports it, mirroring ``KnowledgeRetriever``; otherwise performs a
        single-shot synthesis. Returns the :class:`SynthesisResult` (or raises,
        which the caller turns into a partial result).

        ``prompt_chunks`` is ``ctx.chunks`` fitted to the document-context budget.
        ``working_answer`` is the planner's grounded best-guess ALREADY screened by
        :meth:`_screen_working_answer` (``""`` when the screener dropped it or there
        was none). ``synth_max_tokens`` (``options.tokenCaps.synthesizer``) caps the
        answer's output tokens; it is passed only when set, so the default call is
        unchanged.
        """
        cap_kw: dict[str, Any] = {"max_tokens": synth_max_tokens} if synth_max_tokens else {}
        # idea-2 ablation: feed synthesis ONLY the grounded running best-guess,
        # withholding the gathered chunks/entities, to isolate the interim answer.
        chunks = [] if self._synthesize_working_answer_only else prompt_chunks
        entities = [] if self._synthesize_working_answer_only else ctx.entities
        # Structured rows (NL→SQL / metric tools) flow to synthesis as
        # ``structured_data`` — the synthesizer already renders a structured-data
        # section. Withheld under the working-answer-only ablation, like chunks.
        structured_data = None if self._synthesize_working_answer_only else (ctx.rows or None)
        # idea-2 ablation (complement): withhold the (already-screened) working answer
        # from synthesis while keeping the chunks — isolates idea 2's contribution.
        working_answer = "" if self._synthesize_without_working_answer else working_answer
        # Only pass the resolved language when there is one, so a synthesizer that
        # predates the parameter keeps working on an unresolved session. A follow-up
        # whose tag is only the namespace fallback is not named either: the directive
        # would call the namespace language "the language of the user's question" and
        # contradict the history clause, so synthesis matches the question instead.
        name_language = ctx.answer_language and (ctx.answer_language_detected or not conversation_history)
        synth_kw: dict[str, Any] = {"answer_language": ctx.answer_language} if name_language else {}
        # options.sqlInAnswer: show the SQL behind the rows (only when there is some,
        # so synthesizers that predate the parameter keep working).
        if getattr(ctx, "sql_in_answer", False) and getattr(ctx, "sql_log", None) and structured_data:
            synth_kw["structured_queries"] = list(ctx.sql_log)
            synth_kw["schema_visible"] = getattr(ctx, "schema_visible", False)
        # Enumeration over a document set: tell synthesis to diversify its screened
        # window to one chunk per distinct document. Only passed when set, so the
        # default (non-exhaustive) call is unchanged.
        if getattr(ctx, "exhaustive", False):
            synth_kw["exhaustive"] = True
        if on_token is not None and hasattr(self._synthesizer, "synthesize_stream"):
            return await self._synthesizer.synthesize_stream(
                query,
                chunks,
                entities,
                structured_data=structured_data,
                catalog_summary=catalog_summary,
                conversation_history=conversation_history,
                on_token=on_token,
                working_answer=working_answer,
                **synth_kw,
                **cap_kw,
            )
        return await self._synthesizer.synthesize(
            query,
            chunks,
            entities,
            structured_data=structured_data,
            catalog_summary=catalog_summary,
            conversation_history=conversation_history,
            working_answer=working_answer,
            **synth_kw,
            **cap_kw,
        )

    @staticmethod
    def _supporting_content_with_drops(
        ctx: AccumulatedContext, chunks: list[ChunkResult] | None = None
    ) -> tuple[tuple[dict, ...], int, int]:
        """Split accumulated chunks into citations, graph-only text, and anonymous text.

        The two counts are kept apart because they mean different things. A
        graph-only statement chunk (``uri`` set, no ``source_doc``) is EXPECTED: the
        graph tool produces it, and it surfaces as ``graphContext`` evidence, so it
        is reported but not degraded. A chunk with neither a document id nor a graph
        uri is unattributable evidence that the answer may have used and the
        response cannot show — that one is a genuine degradation.

        ``chunks`` (default: every accumulated chunk) is what to split: the answer
        step passes the chunks fitted to its document-context budget, so the
        response cites only what the answer was given.

        Returns:
            ``(supporting_content, graph_only_count, anonymous_count)``.
        """
        supporting_content: list[dict] = []
        graph_only = 0
        anonymous = 0
        for chunk in ctx.chunks if chunks is None else chunks:
            if _has_document_provenance(chunk):
                supporting_content.append(_supporting_content_from_chunk(chunk))
            elif getattr(chunk, "uri", ""):
                graph_only += 1
            else:
                anonymous += 1
        return tuple(supporting_content), graph_only, anonymous

    @staticmethod
    def _graph_context(ctx: AccumulatedContext) -> tuple[dict, ...]:
        """Map the accumulated entities to ``graph_context`` (empty when none, Req 8.2)."""
        return AgenticRetriever._graph_context_from(ctx.entities)

    @staticmethod
    def _graph_context_from(entities: Sequence[GraphEntity]) -> tuple[dict, ...]:
        """Map a sequence of graph entities to ``graph_context`` (empty when none).

        Built from the screener's output (``synthesis.graph_entities``) on the
        answer path, so a supporting statement the retrieval guardrail dropped is
        gone from the entity's ``properties`` and never surfaces in graphContext,
        exactly as on the standard path.
        """
        return tuple(
            {
                "uri": e.uri,
                "label": e.label,
                "type": e.type,
                "relationships": e.relationships,
                "properties": getattr(e, "properties", {}),
            }
            for e in entities
        )

    async def _screen_working_answer(
        self, working_answer: str, clock: BudgetClock, trace: TraceCollector
    ) -> tuple[str, str]:
        """Screen ``working_answer`` with the retrieval guardrail.

        Returns ``(answer, reason)``: the answer is ``working_answer`` when it
        passes (or when there is nothing to screen / no guardrail configured), else
        ``""``. ``reason`` is the screening outcome — ``""`` when there was nothing
        to screen or no guardrail, ``"passed"`` when it passed, or the drop reason
        (``"intervened"``, ``"timeout"``, ``"error"``). The caller marks the result
        degraded on ``"timeout"`` / ``"error"`` (the guardrail was unreachable and a
        legitimate answer was dropped fail-closed), so a caller can tell the answer
        was written without it, or why a timeout fallback came back empty.

        The planner writes the working answer from documents it read UNSCREENED (its
        assess view hands the model raw chunk snippets), and the answer step renders
        it as system-controlled text and falls back to it verbatim on a synthesis
        timeout. So a prompt-injection payload a guardrail-blocked chunk carried
        could reach the answer prompt, or become the answer, through it. It is
        screened here with the same retrieval guardrail as the retrieved chunks,
        before it is used anywhere.

        Unlike a chunk (fail-open: an unreachable guardrail must not empty every
        answer), the working answer is fail-closed — an intervention, a screening
        timeout or a screener error all drop it — because one un-datamarked text
        that can become the whole answer is not worth letting through unscreened.
        With no retrieval guardrail configured the text is returned unchanged, as
        the chunk path is unscreened then too.
        """
        if not working_answer or self._chunk_screener is None:
            return working_answer, ""
        try:
            results = await asyncio.wait_for(
                self._chunk_screener.ascreen_texts([working_answer]),
                timeout=_WORKING_ANSWER_SCREEN_TIMEOUT_S,
            )
            passed = bool(results) and results[0].passed
            reason = "passed" if passed else "intervened"
        except TimeoutError:
            passed, reason = False, "timeout"
        except Exception as exc:  # noqa: BLE001 - screening must fail closed, never raise out
            logger.warning("agentic_working_answer_screen_error", error=str(exc), error_type=type(exc).__name__)
            passed, reason = False, "error"
        if passed:
            return working_answer, reason
        logger.info("agentic_working_answer_screened_out", reason=reason)
        trace.record("agentic_working_answer", "degraded", clock.elapsed_ms(), detail=f"dropped by screener: {reason}")
        return "", reason

    @staticmethod
    def _build_result(
        *,
        synthesized_answer: str,
        confidence: float,
        supporting_content: tuple[dict, ...],
        graph_context: tuple[dict, ...],
        guardrail_blocked: bool,
        trace: TraceCollector,
        degraded: list[dict],
        partial: bool,
        query_used: str | None = None,
        sparql_generated: str | None = None,
        could_not_answer: bool = False,
        insufficient_context: bool = False,
    ) -> Tier3Result:
        """Assemble the frozen :class:`Tier3Result` for the session.

        Attaches all trace steps recorded up to this point, ordered by invocation
        sequence, and carries the ``partial`` flag and ``degraded_sources``
        through unchanged. ``query_used`` / ``sparql_generated``
        carry the structured query artifacts the loop executed; they
        default to ``None`` for paths that ran no structured tool.
        ``could_not_answer`` is the synthesizer's "no answer in the context" signal,
        set only on the synthesized-answer exit; every best-effort / empty exit
        leaves it False.
        """
        trace_steps = tuple(
            {
                "step": s.step,
                "status": s.status,
                "durationMs": s.duration_ms,
                "detail": s.detail,
                "toolUsed": s.tool_used,
            }
            for s in trace.steps
        )
        return Tier3Result(
            synthesized_answer=synthesized_answer,
            supporting_content=supporting_content,
            graph_context=graph_context,
            confidence=confidence,
            guardrail_blocked=guardrail_blocked,
            trace_steps=trace_steps,
            degraded_sources=tuple(degraded),
            partial=partial,
            query_used=query_used,
            sparql_generated=sparql_generated,
            could_not_answer=could_not_answer,
            insufficient_context=insufficient_context,
        )
