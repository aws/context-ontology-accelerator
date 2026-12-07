# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reasoning controller: drives one Sub_Question's Reasoning_Loop.

:class:`ReasoningController` runs the loop for one Sub_Question or
Exploration_Branch: each Reasoning_Step consumes a step from the shared
:class:`~coa_serve.tier3.agentic.budget.BudgetClock`, asks the planner for
candidate decisions, selects by the hard preference ordering, validates inputs,
invokes the Tool under its timeout, and incorporates the result. The budgets and
the Sub_Question queue belong to the session, so the caps hold for the whole request.

Import discipline: this module never imports ``graphrag_toolkit`` nor any tool
implementation (Tools are passed in and used structurally).
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import structlog

from ...exceptions import AccessDeniedError
from .models import ExplorationBranch, PlannerDecision, StopReason, StopSignalConfig, SubQuestion
from .tools.document_tool import match_window_coverage

if TYPE_CHECKING:  # pragma: no cover - typing only, no runtime/graphrag import
    from .budget import BudgetClock
    from .context import AccumulatedContext
    from .tools.base import Tool, ToolResult
    from .tools.registry import ToolRegistry

logger = structlog.get_logger(__name__)

# SHACL validation hook for structured tool results. The orchestrator binds
# its own ``_run_shacl_validation`` + per-request blocking decision (namespace
# pre-bound) and threads it through the retriever into the loop; the controller
# calls it after a structured tool yields ``(rows, columns)`` so the agentic /
# Deep-Reasoning path gets the SAME rule-validation surface Standard Tier-2 does.
#
# Consistency with Standard mode: the hook always validates and
# records a ``shacl_validate`` trace step (informational), and — when per-request
# blocking is on — WITHHOLDS the flagged rows, exactly like Tier-2's
# ``_apply_shacl_blocking``. It returns the KEPT rows when it filtered any, or
# ``None`` when nothing changed (not blocking, no violations, or skipped); the
# controller swaps the kept rows into the result BEFORE accumulation so a blocked
# row can never ground the synthesized answer. Fail-open — a hook error leaves the
# rows untouched. ``None`` hook (no validator wired) is a no-op.
#   args: (rows, columns, ontology_version, trace) -> kept_rows | None
ShaclHook = Callable[[list[dict], list[str], str, Any], Awaitable["list[dict] | None"]]


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity of two equal-length embedding vectors, in ``[-1.0, 1.0]``.

    Pure Python, local and deterministic (one pair of ~1k-dimension vectors per
    compared reply, so no array library is needed). Returns ``0.0`` for an empty,
    mismatched or zero-norm vector (treated as "cannot compare", i.e. not stable)
    so a degenerate embedding never spuriously signals a stable answer.
    """
    if not a or not b or len(a) != len(b):
        return 0.0
    na = math.sqrt(math.fsum(x * x for x in a))
    nb = math.sqrt(math.fsum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return math.fsum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)


# The hard preference ordering the controller enforces over the planner's
# candidates. Lower rank = more preferred. A strategy tool
# beats a Query_Template, which beats an Ad_Hoc_Query; an ad-hoc query is selected
# only when it is the sole candidate. The sort is stable, so ties within a rank
# preserve the planner's own ordering.
_RANK_STRATEGY = 0
_RANK_TEMPLATE = 1
_RANK_AD_HOC = 2

# Prefix identifying a Retrieval_Strategy_Tool name (``strategy:<value>``).
_STRATEGY_PREFIX = "strategy:"

# Non-strategy tools ranked WITH the strategy tools. Reading a document the agent
# already found is a prepared, deterministic retrieval (no generated query), and
# ranking it below a strategy tool would let any strategy alternative the planner
# lists beside it silently override the planner's explicit choice to read.
_STRATEGY_RANK_TOOLS: frozenset[str] = frozenset({"read_document"})

# options.loopFixes bounds: a tool is not started with less time than this left
# before the synthesis reserve, and at most this many repeated reads get their
# step back per loop.
_MIN_USEFUL_TOOL_S = 2.0
_MAX_REFUNDED_READS = 2
_READ_DOCUMENT_TOOL = "read_document"
_NL_TO_SQL_TOOL = "nl_to_sql"

# options.sufficiencyGuards: at most this many positive checks are held back per
# loop, and only the top name-matched documents count for the partial-read guard.
_MAX_GUARD_DEFERRALS = 2
_GUARD_TOP_MATCHES = 3
# Early-stop signals: at most this many low-confidence "enough" replies are held
# back per loop, and at most this many stability stops are vetoed by a guard.
_MAX_CONFIDENCE_DEFERRALS = 2
_MAX_STABILITY_VETOES = 2


@dataclass
class _LoopSignals:
    """Per-loop stop-signal state: telemetry indexes and the answer-stability streak."""

    sq: int = 0
    loop: int = 0
    # Planner replies that carried stop signals in this loop (the telemetry step index).
    replies: int = 0
    # Answer stability: the previous compared working answer's embedding, the run of
    # consecutive compared replies at or above the threshold, and the context
    # version at the last compared reply (``None`` until the first one).
    prev_embedding: list[float] | None = None
    streak: int = 0
    compared_version: int | None = None
    # Bounded hold-backs: low-confidence "enough" replies, and guard vetoes of a
    # stability stop (separate from the guard's own deferral count).
    confidence_deferrals: int = 0
    stability_vetoes: int = 0


@dataclass
class _Stability:
    """The outcome of one answer-stability update, for telemetry."""

    compared: bool = False
    cosine: float | None = None
    streak: int = 0
    embed_ms: int | None = None


def _request_id() -> str | None:
    """The request id bound to the structlog context, when the caller bound one."""
    value = structlog.contextvars.get_contextvars().get("request_id")
    return value if isinstance(value, str) else None


class PendingSql:
    """A prefetch SQL call still running after its timeout (``options.keepSlowSql``)."""

    def __init__(self, task: asyncio.Future, query: str, start: float) -> None:
        """Hold the running ``task`` for ``query``, started at ``start`` (perf_counter)."""
        self.task = task
        self.query = query
        self.start = start
        self.consumed = False

    def cancel(self) -> None:
        """Stop waiting for the call: cancel it unless its result was already taken."""
        if not self.consumed:
            self.consumed = True
            self.task.cancel()


async def _apply_shacl_hook(
    result: Any, shacl_hook: ShaclHook | None, trace: Any, *, tool: str, ctx: Any = None
) -> Any:
    """Run the agentic SHACL hook over a structured result BEFORE accumulation.

    Shared by the normal tool path and the ``options.keepSlowSql`` late-SQL fold
    A structured tool result carries ``(rows, columns)`` +
    ``ontology_version``; the hook validates them against the published shapes,
    records a ``shacl_validate`` trace step (informational, always), and — when
    per-request blocking is on — returns the KEPT rows so a withheld row never
    enters the context the synthesizer reasons over. ``None`` means no change.
    Fail-open: a hook error leaves the result untouched. Document/graph tools
    leave ``columns`` empty, so the hook self-skips. Returns the (possibly
    row-filtered) result. With ``ctx``, the rows the SQL tool recorded on
    ``ctx.last_sql`` are filtered too, and the result's ``detail`` (traced, and
    shown to the planner) counts only the kept rows.
    """
    if shacl_hook is None or not getattr(result, "rows", None) or not getattr(result, "columns", None):
        return result
    try:
        kept_rows = await shacl_hook(
            list(result.rows),
            list(result.columns),
            result.ontology_version,
            trace,
        )
    except Exception as exc:  # noqa: BLE001 - validation is fail-open
        logger.warning(
            "agentic_shacl_hook_error",
            tool=tool,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return result
    # Blocking withheld one or more rows: swap the surviving rows (and their
    # mirrored ``items``) into the result so neither the accumulated context nor
    # the final synthesis sees a blocked row.
    if kept_rows is not None and len(kept_rows) != len(result.rows):
        total = len(result.rows)
        result = replace(
            result,
            rows=tuple(kept_rows),
            items=tuple({"type": "row", **row} for row in kept_rows),
            detail=_ROW_COUNT_IN_DETAIL.sub(f"{len(kept_rows)} rows", str(getattr(result, "detail", "")), count=1),
        )
        if ctx is not None:
            _withhold_from_last_sql(ctx, total, kept_rows)
    return result


_ROW_COUNT_IN_DETAIL = re.compile(r"\b\d+ rows\b")


def _withhold_from_last_sql(ctx: Any, total: int, kept_rows: list[dict]) -> None:
    """Swap the withheld rows out of ``ctx.last_sql`` as well.

    The SQL tool records its first rows on ``ctx.last_sql`` (options.sqlRevision)
    before the hook runs. The result check and the revise feedback read them from
    there, so they must only ever see the rows that passed blocking.
    """
    last = getattr(ctx, "last_sql", None)
    if not isinstance(last, dict) or last.get("row_count", total) != total:
        return
    ctx.last_sql = {**last, "rows": str(list(kept_rows)[:5])[:1500], "row_count": len(kept_rows)}


async def take_pending_sql(
    ctx: AccumulatedContext,
    trace: Any,
    *,
    wait_s: float = 0.0,
    shacl_hook: ShaclHook | None = None,
) -> bool:
    """Fold a finished pending prefetch SQL result into ``ctx``; wait up to ``wait_s`` for it.

    Returns True when its result (rows, or an empty result) was taken. A late
    failure is traced and leaves the context unchanged; an
    :class:`AccessDeniedError` propagates, as it does from any SQL call.

    The late-folded slow-SQL result is validated through
    ``shacl_hook`` BEFORE ``ctx.add`` — exactly as the normal tool path does —
    so an ``options.keepSlowSql`` row cannot ground the answer unvalidated and
    skip its ``shacl_validate`` trace step. When no hook is supplied (callers
    with validation disabled) the behaviour is unchanged.
    """
    pending = getattr(ctx, "pending_sql", None)
    if pending is None or pending.consumed:
        return False
    if not pending.task.done() and wait_s > 0:
        await asyncio.wait({pending.task}, timeout=wait_s)
    if not pending.task.done() or pending.consumed:
        return False
    pending.consumed = True
    ms = int((time.perf_counter() - pending.start) * 1000)
    try:
        result = pending.task.result()
    except AccessDeniedError:
        raise
    except BaseException as exc:  # noqa: BLE001 - a late SQL failure (or cancel) is only traced
        ctx.record_degraded(_NL_TO_SQL_TOOL, type(exc).__name__)
        trace.record("prefetch_sql_late", "error", ms, detail=type(exc).__name__, tool_used=_NL_TO_SQL_TOOL)
        return False
    # Validate the late slow-SQL rows against the published shapes before
    # they enter the context, mirroring the normal tool path.
    result = await _apply_shacl_hook(result, shacl_hook, trace, tool=_NL_TO_SQL_TOOL, ctx=ctx)
    new_count = ctx.add(result)
    ctx.record_attempt(_NL_TO_SQL_TOOL, {"query": pending.query}, new_count, "succeeded", "prefetch SQL, finished late")
    trace.record("prefetch_sql_late", "success", ms, detail=getattr(result, "detail", ""), tool_used=_NL_TO_SQL_TOOL)
    return True


def insufficiency_reason(ctx: AccumulatedContext) -> str:
    """Why a positive sufficiency check should be held back (``options.sufficiencyGuards``), or ``""``.

    Bounded by the caller: a top name-matched document was read only in part (its
    windows end before the document does), or (``options.keepSlowSql``) the
    prefetch SQL for the whole question is still running and no rows are in yet.
    The reason is phrased as the next action for the planner.
    """
    if not getattr(ctx, "sufficiency_guards", False):
        return ""
    pending = getattr(ctx, "pending_sql", None)
    if pending is not None and not pending.consumed and not (getattr(ctx, "rows", None) or []):
        return "the SQL query for the whole question is still running: wait for it before answering"
    top = (getattr(ctx, "document_matches", None) or [])[:_GUARD_TOP_MATCHES]
    chunks = getattr(ctx, "chunks", None) or []
    for match in top:
        coverage = match_window_coverage(match, chunks)
        if coverage is not None and coverage[0] < coverage[1]:
            end, total = coverage
            key = match.get("source_key") or ""
            return f"document {key[:120]} was read only to character {end} of {total}: read it from offset {end}"
    return ""


# Instruction the real (Bedrock Converse) planner is given so it proposes
# preference-ordered candidates; the controller still enforces the ordering below
# deterministically, so a misbehaving planner cannot defeat the preference.
TOOL_PREFERENCE_INSTRUCTION = (
    "Prefer a Retrieval_Strategy_Tool (name 'strategy:<value>') or a prepared "
    "Query_Template over generating an ad-hoc graph query. A strategy tool wins "
    "ties with a template. Only generate an ad-hoc query when no strategy tool and "
    "no template can be fully populated for the intended retrieval."
)


@runtime_checkable
class StepPlanner(Protocol):
    """The reasoning planner the controller consults each Reasoning_Step.

    A separate Bedrock Converse concern from final synthesis; the controller depends only on this narrow Protocol so
    unit tests can drive the loop with a scripted, deterministic fake.

    ``propose_steps`` returns the candidate next-step decisions for the current
    accumulated context; the controller selects among them by the hard
    preference ordering. Returning an empty list signals that no Tool can
    be selected. ``check_sufficiency`` returns the explicit boolean
    Sufficiency_Check decision after a step.
    """

    async def propose_steps(
        self,
        *,
        sub_question: SubQuestion,
        context: AccumulatedContext,
        tool_specs: list[dict],
    ) -> list[PlannerDecision] | None:
        """Return candidate next-step decisions (empty = none proposed; ``None`` = the call failed)."""
        ...

    async def check_sufficiency(self, *, sub_question: SubQuestion, context: AccumulatedContext) -> bool:
        """Return the boolean Sufficiency_Check decision for the context so far."""
        ...


@runtime_checkable
class EmbedFn(Protocol):
    """Minimal embed interface for the answer-stability signal (``async embed(text) -> vector``).

    Satisfied by the same embed client the vector tool uses (``clients.llm``), so
    the controller reuses the request's existing embedding backend rather than
    taking a new dependency. Optional: when absent, the stability signal is off.
    """

    async def embed(self, text: str) -> list[float]:
        """Return the embedding vector for ``text``."""
        ...


def _schema_base_type(type_hint: str) -> type | tuple[type, ...] | None:
    """Map an input-schema type-hint string to the Python type(s) to check.

    The Tool input schemas declare field types as short hint strings (e.g.
    ``"str"``, ``"int"``, ``"list[str]"``, ``"list"``). This maps the leading
    token to a concrete type for a lightweight conformance check; an unrecognized
    hint maps to ``None`` (no type check, only presence/known-field is enforced).
    """
    hint = type_hint.strip().lower()
    if hint.startswith("str"):
        return str
    if hint.startswith("bool"):
        return bool
    if hint.startswith("int"):
        return int
    if hint.startswith("float"):
        return (int, float)
    if hint.startswith("list") or hint.startswith("tuple"):
        return (list, tuple)
    if hint.startswith("dict"):
        return dict
    return None


def validate_inputs(inputs: dict[str, Any], input_schema: dict[str, Any]) -> list[str]:
    """Return the ways ``inputs`` fail ``input_schema``'s declared contract.

    Conformance here means: every supplied key is a field the Tool declares, and
    every supplied value matches the declared field type. A Tool may declare more
    fields than a given call supplies (most fields are optional / mode-specific),
    so missing declared fields are NOT a violation — only unknown fields and type
    mismatches are. A declared field sent as ``None`` counts as left out (the
    planner sometimes sends ``null`` for an optional field). An empty
    ``input_schema`` (e.g. the ontology tool) therefore rejects any supplied field.
    """
    violations: list[str] = []
    for key, value in inputs.items():
        if value is None and key in input_schema:
            continue
        if key not in input_schema:
            violations.append(f"unknown field {key!r}")
            continue
        hint = input_schema[key]
        if not isinstance(hint, str):
            continue
        expected = _schema_base_type(hint)
        if expected is None:
            continue
        # bool is a subclass of int — guard the int case explicitly.
        if expected is int and isinstance(value, bool):
            violations.append(f"field {key!r} expected {hint!r}, got bool")
            continue
        if not isinstance(value, expected):
            violations.append(f"field {key!r} expected {hint!r}, got {type(value).__name__}")
    return violations


class ReasoningController:
    """Drives one Sub_Question's Reasoning_Loop.

    A single controller instance is reused across every Sub_Question and
    Exploration_Branch of a session; it is stateless between loops (all mutable
    state lives on the shared :class:`AccumulatedContext` and :class:`BudgetClock`
    passed in), so it is safe to reuse.

    Args:
        planner: The :class:`StepPlanner` consulted for next-step selection and
            the Sufficiency_Check. Mocked with scripted decisions in unit tests.
        per_tool_timeout_s: Per-Tool invocation timeout in seconds (default 30). A Tool whose
            ``invoke`` raises or does not return within this window is recorded as a
            degraded source and the loop continues.
    """

    def __init__(
        self,
        planner: StepPlanner,
        *,
        per_tool_timeout_s: float = 30.0,
        max_no_progress_steps: int = 3,
        ontology_edge_mode: str = "soft_prior",
        embed_fn: EmbedFn | None = None,
        stop_signals: StopSignalConfig | None = None,
    ) -> None:
        """Bind the planner and per-session loop tuning (timeout, escalation, edge mode)."""
        self._planner = planner
        self._per_tool_timeout_s = per_tool_timeout_s
        # How the resolved ontology constrains an edge-typed traversal's edge_types
        # (see _apply_ontology_edge_filter).
        self._ontology_edge_mode = (
            ontology_edge_mode if ontology_edge_mode in ("soft_prior", "strict") else "soft_prior"
        )
        # Consecutive no-progress steps tolerated before ``no_new_information``, so
        # the planner can escalate to a different tool; bounded by the step/time budgets.
        self._max_no_progress_steps = max(1, max_no_progress_steps)
        # Early-stop signals (service-scoped, injected here rather than carried on the
        # per-request context, which sub-question forks do not copy). Answer
        # stability: when an embed function is supplied AND the similarity threshold
        # is > 0, a step that made retrieval progress but left the working ANSWER
        # semantically unchanged (cosine of consecutive working-answer embeddings >=
        # the threshold) counts toward a stability streak. This catches the loop
        # pulling fresh-but-redundant chunks that never move the answer. Default
        # off: a threshold of 0 never influences the stop decision.
        self._embed_fn = embed_fn
        self._stop_signals = stop_signals if stop_signals is not None else StopSignalConfig()

    async def run_one_loop(
        self,
        sub_question: SubQuestion,
        ctx: AccumulatedContext,
        registry: ToolRegistry,
        clock: BudgetClock,
        queue: deque,
        trace: Any,
        *,
        namespace: str,
        excluded_tools: frozenset[str] | None = None,
        tool_context: dict | None = None,
        sq_index: int = 0,
        loop_index: int = 0,
        shacl_hook: ShaclHook | None = None,
    ) -> StopReason | None:
        """Run the Reasoning_Loop for ``sub_question`` until it stops.

        Each iteration is one Reasoning_Step: consume a step from the shared clock
        (Req 4.5/6.4), ask the planner for candidate next steps and select the
        most-preferred (Req 5), validate its inputs against the Tool contract
        (Req 2.5), constrain any traversal edge types to the resolved ontology
        (Req 3.4/3.9), invoke the Tool under the per-Tool timeout (Req 9.1-9.2),
        incorporate the result before the next selection (Req 4.2), open
        Exploration_Branches under the fan-out cap (Req 13.4), then stop on no new
        information (Req 6.3) or a positive Sufficiency_Check (Req 6.1-6.2).

        Args:
            sub_question: The Sub_Question this loop resolves.
            ctx: The shared accumulated context (working memory) for the session.
            registry: The Tool registry the planner selects from.
            clock: The shared aggregate budget clock.
            queue: The session's FIFO queue of pending Sub_Questions; opened
                Exploration_Branches are appended here (Req 13.4).
            trace: The :class:`TraceCollector` (used structurally via ``record``).
            namespace: The originating request namespace; every Tool invocation in
                this loop is scoped to it (Req 1.5).
            excluded_tools: Tool names withheld from the planner for this request
                (source-composition gating); ``None`` exposes the full registry.
            tool_context: Out-of-band per-request context (e.g. profile, options,
                model_id) merged into every Tool invocation's inputs.
            sq_index: Index of the sub-question this loop serves (stop-signal telemetry).
            loop_index: 0 for the sub-question's own loop, ``n`` for its n-th
                exploration branch (stop-signal telemetry).
            shacl_hook: Optional SHACL validator. When set, it is called after
                a structured tool yields ``(rows, columns)`` so the agentic /
                Deep-Reasoning path gets the same rule-validation surface Standard
                Tier-2 does: always informational (records a ``shacl_validate``
                step), and — when per-request blocking is on — returns the kept
                rows so flagged rows are withheld before synthesis. ``None``
                disables validation on this loop.

        Returns:
            The per-Sub_Question stop reason — ``max_steps_reached`` (Req 4.5/6.4),
            ``time_budget_expired`` (Req 7.4), ``no_new_information`` (Req 6.3),
            ``sufficiency_satisfied`` (Req 6.1-6.2), or ``answer_stable`` (the
            single-call answer-stability stop) — or ``None`` when the loop
            ended because no Tool could be selected (Req 4.7). The session
            aggregates these into the terminal stop reason.
        """
        state = _LoopSignals(sq=sq_index, loop=loop_index)
        stop: StopReason | None = None
        try:
            stop = await self._run_loop(
                sub_question,
                ctx,
                registry,
                clock,
                queue,
                trace,
                state,
                namespace=namespace,
                excluded_tools=excluded_tools,
                tool_context=tool_context,
                shacl_hook=shacl_hook,
            )
            return stop
        finally:
            if self._stop_signals.elicit:
                # One record per loop exit, including None and budget stops; an
                # exception leaves ``stop`` as None.
                trace.record(
                    "subquestion_stop",
                    "success",
                    clock.elapsed_ms(),
                    detail={
                        "sq": state.sq,
                        "loop": state.loop,
                        "reason": str(stop) if stop is not None else None,
                        "steps": state.replies,
                    },
                )

    async def _run_loop(
        self,
        sub_question: SubQuestion,
        ctx: AccumulatedContext,
        registry: ToolRegistry,
        clock: BudgetClock,
        queue: deque,
        trace: Any,
        state: _LoopSignals,
        *,
        namespace: str,
        excluded_tools: frozenset[str] | None,
        tool_context: dict | None,
        shacl_hook: ShaclHook | None = None,
    ) -> StopReason | None:
        """The body of :meth:`run_one_loop`; ``state`` holds its stop-signal state."""
        trace.record("subquestion_start", "success", clock.elapsed_ms(), detail=sub_question.text[:80])

        # Consecutive no-progress steps tolerated before stopping (reset on progress).
        # A no-progress step that REPEATS an already-tried approach counts against the
        # streak (the planner is stuck); one that tries something NOVEL does not (that
        # is escalation, which we encourage). ``tried`` holds the attempted-approach
        # signatures; the aggregate step/time budgets bound it regardless.
        no_progress = 0
        tried: set[str] = set()
        # options.loopFixes: drop unknown planner fields instead of rejecting the
        # call, never start a tool once the budget is spent, and give back the step
        # of a read that returned nothing new (bounded by _MAX_REFUNDED_READS).
        loop_fixes = ((tool_context or {}).get("options") or {}).get("loopFixes") is True
        refunded_reads = 0
        guard_deferrals = 0
        # The threshold never exceeds the configured per-tool cap, so a cap below it
        # does not stop every loop.
        min_useful_s = min(_MIN_USEFUL_TOOL_S, self._per_tool_timeout_s)
        single_call = getattr(ctx, "single_call_steps", False) is True

        while True:
            # Time_Budget bounds the loop in aggregate: stop before a new
            # step once the wall clock is spent.
            if clock.expired():
                return StopReason.time_budget_expired

            # Aggregate max-step cap.
            if not clock.try_consume_step():
                return StopReason.max_steps_reached

            # options.keepSlowSql: a prefetch SQL that finished late joins the context.
            await take_pending_sql(ctx, trace, shacl_hook=shacl_hook)

            # options.loopFixes: a planner call whose tool could not start is wasted;
            # stop on the time budget before making it.
            if loop_fixes and clock.tool_deadline_s(self._per_tool_timeout_s) < min_useful_s:
                clock.refund_step()
                trace.record("budget_spent", "success", clock.elapsed_ms(), detail="no time left for another step")
                return StopReason.time_budget_expired

            # Next-step selection over the accumulated context. The
            # stop-signal carrier is cleared first, so any exit that writes nothing
            # (a failed call, a fake planner, no tools) reads as "no signal".
            ctx.last_stop_signals = None
            propose_start = time.perf_counter()
            candidates = await self._planner.propose_steps(
                sub_question=sub_question, context=ctx, tool_specs=registry.specs(exclude=excluded_tools)
            )
            propose_ms = int((time.perf_counter() - propose_start) * 1000)
            decision = self._select_decision(candidates or [])
            # options.singleCallSteps: the propose reply carries the stop signals. While
            # any knob is on, every parsed reply first updates the stability streak and
            # is then recorded, before any stop decision acts on it.
            tracked = single_call and candidates is not None and self._stop_signals.elicit
            signals = getattr(ctx, "last_stop_signals", None) if tracked else None
            answer = signals.working_answer if signals is not None else ""
            stability = _Stability(streak=state.streak)
            if tracked:
                stability = await self._stability_update(
                    state,
                    answer,
                    ctx,
                    clock,
                    productive_since_last=state.compared_version != ctx.content_version,
                )
            if candidates == [] and single_call:
                # options.singleCallSteps: an empty proposal is the planner's "enough"
                # (a failed or unparseable call returns None and never stops the loop).
                # It took no tool, so the step is given back. The guards can still hold
                # it back (bounded), as for a positive sufficiency check; after them, a
                # reported confidence under the configured bar holds it back too (also
                # bounded, so the loop still ends on its step/time budget).
                clock.refund_step()
                reason = insufficiency_reason(ctx) if guard_deferrals < _MAX_GUARD_DEFERRALS else ""
                confidence_hold = (
                    not reason
                    and state.confidence_deferrals < _MAX_CONFIDENCE_DEFERRALS
                    and not self._confidence_ok(signals)
                )
                if tracked:
                    self._record_reply(
                        trace,
                        clock,
                        state,
                        phase="loop",
                        empty=True,
                        signals=signals,
                        answer=answer,
                        stability=stability,
                        held_back="guard" if reason else "confidence" if confidence_hold else None,
                        propose_ms=propose_ms,
                    )
                if reason:
                    guard_deferrals += 1
                    ctx.record_attempt("sufficiency_check", {}, 0, "held_back", reason)
                    trace.record("sufficiency_guard", "success", clock.elapsed_ms(), detail=reason[:300])
                    continue
                if confidence_hold:
                    state.confidence_deferrals += 1
                    hold = self._confidence_hold_reason(signals)
                    ctx.record_attempt("sufficiency_check", {}, 0, "held_back", hold)
                    trace.record("sufficiency_confidence_hold", "success", clock.elapsed_ms(), detail=hold)
                    continue
                trace.record("next_step_select", "success", clock.elapsed_ms(), detail="planner_says_enough")
                return StopReason.sufficiency_satisfied
            if tracked and candidates:
                # The working answer has stopped moving: stop before running the proposed
                # tool, unless a sufficiency guard still has a reason to continue (its own
                # bounded count, so the guard's hold-backs on "enough" are untouched).
                held: str | None = None
                veto = ""
                stable_stop = False
                if self._stability_reached(state, stability):
                    veto = insufficiency_reason(ctx) if state.stability_vetoes < _MAX_STABILITY_VETOES else ""
                    if veto:
                        state.stability_vetoes += 1
                        held = "stability_veto"
                    else:
                        stable_stop = True
                self._record_reply(
                    trace,
                    clock,
                    state,
                    phase="loop",
                    empty=False,
                    signals=signals,
                    answer=answer,
                    stability=stability,
                    held_back=held,
                    propose_ms=propose_ms,
                )
                if held:
                    trace.record("answer_stability", "success", clock.elapsed_ms(), detail=f"stop vetoed: {veto[:280]}")
                if stable_stop:
                    clock.refund_step()
                    trace.record(
                        "answer_stability",
                        "success",
                        clock.elapsed_ms(),
                        detail=f"working answer stable for {state.streak} compared step(s); stopping",
                    )
                    return StopReason.answer_stable
            if decision is None:
                # No Tool can be selected — stop initiating steps.
                trace.record("next_step_select", "success", clock.elapsed_ms(), detail="no_tool_selectable")
                return None

            tool = registry.get(decision.tool_name)
            if tool is None or (excluded_tools and decision.tool_name in excluded_tools):
                # The planner named a Tool that is not registered — or one withheld
                # from it for this request, which it was never offered; treat as
                # nothing-selectable for this step and continue.
                ctx.record_attempt(decision.tool_name, decision.inputs, 0, "unknown_tool", decision.reasoning)
                trace.record(
                    "next_step_select",
                    "error",
                    clock.elapsed_ms(),
                    detail=f"unknown_tool:{decision.tool_name}",
                )
                continue

            # Constrain traversal edge types to the resolved ontology
            # BEFORE validating/invoking, so an absent edge type is never traversed.
            decision = self._apply_ontology_edge_filter(decision, ctx, clock, trace)

            trace.record(
                "next_step_select",
                "success",
                clock.elapsed_ms(),
                detail=f"{decision.tool_name}: {decision.reasoning}"[:200],
                tool_used=decision.tool_name,
            )

            # An Ad_Hoc_Query was selected only because no strategy tool / template
            # fit (the preference sort guarantees this) — record that.
            if decision.is_ad_hoc:
                trace.record(
                    "ad_hoc_query",
                    "success",
                    clock.elapsed_ms(),
                    detail=(
                        "ad-hoc query generated: no Retrieval_Strategy_Tool and no Query_Template was fully populatable"
                    ),
                    tool_used=decision.tool_name,
                )

            # Input-contract validation: do NOT invoke a non-conforming
            # Tool; record the violation and continue the loop.
            violations = validate_inputs(decision.inputs, tool.input_schema)
            if violations and loop_fixes:
                unknown = sorted(k for k in decision.inputs if k not in tool.input_schema)
                if unknown:
                    kept = {k: v for k, v in decision.inputs.items() if k in tool.input_schema}
                    decision = replace(decision, inputs=kept)
                    violations = validate_inputs(kept, tool.input_schema)
                    trace.record(
                        "unknown_fields_dropped",
                        "success",
                        clock.elapsed_ms(),
                        detail=f"{decision.tool_name}: dropped {unknown}",
                        tool_used=decision.tool_name,
                    )
            if violations:
                ctx.record_attempt(decision.tool_name, decision.inputs, 0, "invalid_input", decision.reasoning)
                trace.record(
                    decision.tool_name,
                    "error",
                    0,
                    detail=f"input_contract_violation: {'; '.join(violations)}",
                    tool_used=decision.tool_name,
                )
                continue

            # options.loopFixes: with less than _MIN_USEFUL_TOOL_S left before the
            # synthesis reserve the call would time out at once; stop on the time
            # budget instead of spending a step on it.
            if loop_fixes and clock.tool_deadline_s(self._per_tool_timeout_s) < min_useful_s:
                trace.record(
                    "budget_spent",
                    "success",
                    clock.elapsed_ms(),
                    detail=f"{decision.tool_name} not started: no time left before the synthesis reserve",
                    tool_used=decision.tool_name,
                )
                return StopReason.time_budget_expired

            # A tool that declares ``wants_context`` (the anchored document reader)
            # also receives the accumulated context and the sub-question, out of
            # band, so it can anchor on what the loop already retrieved. No other
            # tool's invocation changes.
            call_context = tool_context
            if getattr(tool, "wants_context", False) is True:
                call_context = {**(tool_context or {}), "accumulated_context": ctx, "sub_question": sub_question.text}
            pending = getattr(ctx, "pending_sql", None)
            if decision.tool_name == _NL_TO_SQL_TOOL and pending is not None and not pending.consumed:
                # options.keepSlowSql: wait for the SQL already running for the whole
                # question instead of writing a new query with even less time to finish.
                taken = await take_pending_sql(
                    ctx,
                    trace,
                    wait_s=clock.tool_deadline_s(self._per_tool_timeout_s),
                    shacl_hook=shacl_hook,
                )
                trace.record(
                    "pending_sql_wait",
                    "success" if taken else "timeout",
                    clock.elapsed_ms(),
                    detail="used the prefetch SQL" if taken else "prefetch SQL still running",
                    tool_used=_NL_TO_SQL_TOOL,
                )
                continue
            result, status, ms = await self._invoke_with_timeout(
                tool, decision.inputs, namespace, clock, tool_context=call_context
            )

            if status != "success":
                # Tool raised or timed out: record the degraded source and continue
                # without terminating retrieval. An ad-hoc execution
                # failure additionally retains no partial results — which
                # holds naturally since a failed invoke yields no result to add.
                ctx.record_degraded(decision.tool_name, status)
                ctx.record_attempt(decision.tool_name, decision.inputs, 0, status, decision.reasoning)
                detail = f"{decision.tool_name} {status}"
                if decision.is_ad_hoc:
                    detail = f"ad-hoc query execution {status}: no results retained"
                trace.record(decision.tool_name, status, ms, detail=detail, tool_used=decision.tool_name)
                continue

            assert result is not None  # status == "success" guarantees a result

            # Agentic SHACL validation, BEFORE accumulation, so a
            # withheld row never enters the context the synthesizer reasons over.
            # Shared with the keepSlowSql late-fold via ``_apply_shacl_hook``.
            result = await _apply_shacl_hook(result, shacl_hook, trace, tool=decision.tool_name, ctx=ctx)

            # Incorporate the (possibly row-filtered) result BEFORE selecting the
            # next step (Req 4.2).
            new_count = ctx.add(result)
            result_degraded_reason = result.degraded_reason
            if result_degraded_reason:
                ctx.record_degraded(decision.tool_name, result_degraded_reason)
            # Documents matched by name (find_documents) are kept on the context so
            # the planner summary can list them; only that tool emits such items.
            matches = [i for i in result.items if isinstance(i, dict) and i.get("type") == "document_match"]
            if matches:
                ctx.add_document_matches(matches)
            # If the result carried the determined ontology (an Ontology_Lookup_Tool
            # success), cache it on the shared context so the ontology-constrained
            # edge filter and the planner's context summary can use it
            # on later steps this request. Resolving a not-yet-known
            # ontology is preparatory progress, not "no new information".
            ontology_resolved = self._maybe_cache_ontology(result, ctx, clock, trace)
            # Similarly, a graph ``edge_types`` discovery probe surfaces the real
            # predicates present on the anchored entities (soft-prior). It
            # gathers no chunks/entities (new_count==0) but learning traversable
            # predicates the pruned ontology omits is preparatory PROGRESS, not
            # "no new information" — cache them for the planner's next step.
            edges_discovered = self._maybe_cache_present_edges(result, ctx, clock, trace)
            # Record the attempt so the planner can see what it tried and whether it
            # produced anything (informs escalation / avoids repeats).
            attempt_status = "degraded" if result_degraded_reason else "succeeded"
            ctx.record_attempt(decision.tool_name, decision.inputs, new_count, attempt_status, decision.reasoning)
            trace.record(
                decision.tool_name,
                attempt_status,
                ms,
                detail=result.detail,
                tool_used=decision.tool_name,
            )

            # Open Exploration_Branches when the result surfaces multiple directions,
            # subject to the aggregate fan-out cap.
            self._enqueue_branches(result, sub_question, queue, clock, trace)

            if (
                loop_fixes
                and new_count == 0
                and decision.tool_name == _READ_DOCUMENT_TOOL
                and refunded_reads < _MAX_REFUNDED_READS
            ):
                # The window was already in the context: the step did no work.
                refunded_reads += 1
                clock.refund_step()
                ctx.record_attempt(
                    decision.tool_name,
                    decision.inputs,
                    0,
                    "already_read",
                    "this window is already in the context; read a different offset or another document",
                )
            if new_count == 0 and not ontology_resolved and not edges_discovered:
                # A NOVEL approach (tool+inputs not tried before this sub-question)
                # RESETS the streak first, so a diversifying planner earns fresh
                # tolerance while one stuck REPEATING the same approach exhausts it at
                # ``max_no_progress_steps``.
                signature = self._attempt_signature(decision)
                is_repeat = signature in tried
                tried.add(signature)
                if not is_repeat:
                    no_progress = 0  # novel escalation — earn a fresh streak
                no_progress += 1
                trace.record(
                    "no_progress_step",
                    "success",
                    clock.elapsed_ms(),
                    detail=(
                        f"no new information ({'REPEAT' if is_repeat else 'novel escalation'}; "
                        f"streak {no_progress}/{self._max_no_progress_steps}) — "
                        "planner should try a different tool, reframe, or switch modality"
                    ),
                    tool_used=decision.tool_name,
                )
                if no_progress >= self._max_no_progress_steps:
                    return StopReason.no_new_information
                continue

            # Progress was made this step: reset the retrieval no-progress streak.
            # (Answer stability keeps its own streak; it never touches this one.)
            no_progress = 0

            # Boolean Sufficiency_Check + the agent's running grounded best-guess
            # answer. ``_assess`` returns both in one planner
            # call; the working answer (grounded ONLY in gathered context) is stored
            # so it carries across steps and is handed to the synthesizer.
            if single_call:
                # The next propose call decides whether to stop; no separate check.
                continue
            assess_start = time.perf_counter()
            sufficient, working_answer = await self._assess(sub_question, ctx)
            assess_ms = int((time.perf_counter() - assess_start) * 1000)
            signals = getattr(ctx, "last_stop_signals", None)
            voted_enough = sufficient
            held = None
            if working_answer:
                ctx.set_working_answer(sub_question.text, working_answer)
            if sufficient and guard_deferrals < _MAX_GUARD_DEFERRALS:
                reason = insufficiency_reason(ctx)
                if reason:
                    guard_deferrals += 1
                    sufficient = False
                    held = "guard"
                    ctx.record_attempt("sufficiency_check", {}, 0, "held_back", reason)
                    trace.record("sufficiency_guard", "success", clock.elapsed_ms(), detail=reason[:300])
            if sufficient and not self._confidence_ok(signals):
                # The confidence bar, after the guards. Each held-back check followed
                # a productive tool step, so the step budget bounds it.
                sufficient = False
                held = "confidence"
                hold = self._confidence_hold_reason(signals)
                ctx.record_attempt("sufficiency_check", {}, 0, "held_back", hold)
                trace.record("sufficiency_confidence_hold", "success", clock.elapsed_ms(), detail=hold)
            # Answer stability runs only when the check did not stop the loop. This
            # step was productive (no-progress steps returned or continued above),
            # so the reply is compared without the content-growth gate.
            stability = _Stability(streak=state.streak)
            if not sufficient:
                stability = await self._stability_update(state, working_answer, ctx, clock, productive_since_last=True)
            if self._stop_signals.elicit:
                self._record_reply(
                    trace,
                    clock,
                    state,
                    phase="loop",
                    empty=voted_enough,
                    signals=signals,
                    answer=working_answer,
                    stability=stability,
                    held_back=held,
                    propose_ms=assess_ms,
                )
            if sufficient:
                return StopReason.sufficiency_satisfied
            if self._stability_reached(state, stability):
                # The working answer sat still for ``stability_steps`` compared steps
                # in a row: the loop pulls redundant content. The assess path reports
                # ``no_new_information`` for this.
                trace.record(
                    "answer_stability",
                    "success",
                    clock.elapsed_ms(),
                    detail=f"working answer stable for {state.streak} compared step(s); stopping",
                )
                return StopReason.no_new_information

    def _confidence_ok(self, signals: Any) -> bool:
        """Whether a reply's reported confidence clears the configured bar.

        Always true with no bar (``min_confidence == 0``). Otherwise a missing
        signal or confidence counts as below the bar, so a malformed reply leans
        toward retrieving more rather than stopping.
        """
        bar = self._stop_signals.min_confidence
        if bar <= 0:
            return True
        confidence = getattr(signals, "confidence", None)
        return confidence is not None and confidence >= bar

    def _confidence_hold_reason(self, signals: Any) -> str:
        """The planner-facing reason a low-confidence "enough" was held back."""
        confidence = getattr(signals, "confidence", None)
        reported = f"{confidence:.2f}" if confidence is not None else "not reported"
        return (
            f"confidence {reported} < {self._stop_signals.min_confidence:.2f}: "
            "gather the part of the question still unanswered"
        )

    def _stability_reached(self, state: _LoopSignals, stability: _Stability) -> bool:
        """Whether this reply's own comparison left the streak at the configured window.

        A skipped reply carries no stability evidence, so it never stops the loop.
        Otherwise a streak reached on a held-back empty reply would stop the next
        reply (skipped, since no tool ran) before the hold-back gathered anything.
        """
        return (
            stability.compared
            and self._stop_signals.similarity_threshold > 0
            and state.streak >= self._stop_signals.stability_steps
        )

    async def _stability_update(
        self,
        state: _LoopSignals,
        answer: str,
        ctx: AccumulatedContext,
        clock: BudgetClock,
        *,
        productive_since_last: bool,
    ) -> _Stability:
        """Compare ``answer`` with the previous compared working answer and update the streak.

        A reply is *skipped* (no increment, no reset, previous answer kept) when
        the context has not grown since the last compared reply, when the answer
        is empty, when no embed runs (no embed backend, or the similarity
        threshold is 0 with telemetry off), when too little time is left, or when
        the embed fails or times out. A compared reply increments the streak when
        its cosine with the previous answer is at or above a positive threshold
        and resets it otherwise; either way it becomes the previous answer, so the
        recorded cosines are always between consecutive compared answers.
        """
        result = _Stability(streak=state.streak)
        config = self._stop_signals
        if not productive_since_last or not answer or self._embed_fn is None:
            return result
        if not (config.similarity_threshold > 0 or config.telemetry):
            return result
        timeout_s = clock.tool_deadline_s(self._per_tool_timeout_s)
        if timeout_s < min(_MIN_USEFUL_TOOL_S, self._per_tool_timeout_s):
            return result
        start = time.perf_counter()
        vector = await self._embed_answer(answer, timeout_s)
        result.embed_ms = int((time.perf_counter() - start) * 1000)
        if vector is None:
            return result
        result.compared = True
        state.compared_version = getattr(ctx, "content_version", 0)
        if state.prev_embedding is not None:
            result.cosine = _cosine_similarity(state.prev_embedding, vector)
            if config.similarity_threshold > 0 and result.cosine >= config.similarity_threshold:
                state.streak += 1
            else:
                state.streak = 0
        state.prev_embedding = vector
        result.streak = state.streak
        return result

    def _record_reply(
        self,
        trace: Any,
        clock: BudgetClock,
        state: _LoopSignals | None,
        *,
        phase: str,
        empty: bool,
        signals: Any,
        answer: str,
        stability: _Stability,
        held_back: str | None,
        propose_ms: int | None,
    ) -> None:
        """Record one reply's stop signals: a ``stop_signals`` trace step and one log line.

        ``empty`` is the reply's own stop vote (an empty proposal, or a positive
        sufficiency check). The working answer is never recorded, only its
        SHA-256 and length.
        """
        if state is not None:
            state.replies += 1
        detail = {
            "phase": phase,
            "sq": state.sq if state is not None else None,
            "loop": state.loop if state is not None else None,
            "step": state.replies if state is not None else 0,
            "empty": empty,
            "confidence": getattr(signals, "confidence", None),
            "cosine": round(stability.cosine, 6) if stability.cosine is not None else None,
            "streak": stability.streak,
            "compared": stability.compared,
            "held_back": held_back,
            "repaired": getattr(signals, "repaired", False),
            "reply_chars": getattr(signals, "reply_chars", 0),
            "propose_ms": propose_ms,
            "embed_ms": stability.embed_ms,
            "elapsed_ms": clock.elapsed_ms(),
            "answer_sha256": hashlib.sha256(answer.encode("utf-8")).hexdigest() if answer else None,
            "answer_chars": len(answer),
        }
        trace.record("stop_signals", "success", clock.elapsed_ms(), detail=detail)
        logger.info("deep_reasoning_stop_signals", request_id=_request_id(), **detail)

    async def _embed_answer(self, text: str, timeout_s: float) -> list[float] | None:
        """Embed a working answer for the stability check; ``None`` on any failure.

        Bounded by ``timeout_s`` (the deadline-aware tool timeout, so it never eats
        the synthesis reserve); a slower embed is cancelled. Never raises and never
        aborts the loop: an embed error or timeout degrades to ``None`` (the reply
        is skipped) and the loop continues under the budget/step caps.
        """
        if self._embed_fn is None:
            return None
        try:
            vector = await asyncio.wait_for(self._embed_fn.embed(text), timeout=timeout_s)
        except TimeoutError:
            logger.warning("answer_stability_embed_timeout", timeout_s=timeout_s)
            return None
        except Exception as exc:  # noqa: BLE001 - controller must never raise
            logger.warning("answer_stability_embed_failed", error=str(exc), error_type=type(exc).__name__)
            return None
        return vector if vector else None

    async def assess(self, sub_question: SubQuestion, ctx: AccumulatedContext) -> tuple[bool, str]:
        """Public form of :meth:`_assess`, for the session's evidence prefetch."""
        return await self._assess(sub_question, ctx)

    def prefetch_gate(
        self,
        sufficient: bool,
        ctx: AccumulatedContext,
        trace: Any,
        clock: BudgetClock,
        *,
        guard_held: bool = False,
    ) -> bool:
        """Apply the confidence bar to the prefetch sufficiency decision (after its guards).

        Reads the signals the prefetch :meth:`assess` wrote to ``ctx`` and returns
        ``False`` (run the loop) when the check said sufficient but its reported
        confidence is under the bar or missing. With no bar the decision is
        unchanged. While any knob is on, the decision is recorded as a
        ``stop_signals`` step with ``phase: "prefetch"``, with the loop records'
        meaning: ``empty`` is the check's own vote, and ``guard_held`` (a guard
        turned a positive check into "not sufficient") shows as ``held_back:
        "guard"``. The prefetch working answer never seeds a loop's stability
        comparison.
        """
        if not self._stop_signals.elicit:
            return sufficient
        signals = getattr(ctx, "last_stop_signals", None)
        hold = sufficient and not self._confidence_ok(signals)
        self._record_reply(
            trace,
            clock,
            None,
            phase="prefetch",
            empty=sufficient or guard_held,
            signals=signals,
            answer=getattr(signals, "working_answer", "") or "",
            stability=_Stability(),
            held_back="guard" if guard_held else "confidence" if hold else None,
            propose_ms=None,
        )
        if hold:
            trace.record(
                "sufficiency_confidence_hold",
                "success",
                clock.elapsed_ms(),
                detail=self._confidence_hold_reason(signals),
            )
        return sufficient and not hold

    async def check_sql_result(self, question: str, ctx: AccumulatedContext) -> str:
        """Ask the planner for a defect in the latest SQL result (options.sqlResultCheck).

        Returns ``""`` when there is no SQL result with rows yet, the planner has
        no such check, or the check fails; never raises.
        """
        check = getattr(self._planner, "check_sql_result", None)
        last = getattr(ctx, "last_sql", None)
        if not callable(check) or not last or last.get("row_count") == 0:
            return ""
        try:
            return (
                await check(
                    question=question, sql=str(last["sql"]), rows=str(last["rows"]), row_count=last.get("row_count")
                )
                or ""
            )
        except Exception as exc:  # noqa: BLE001 - controller must never raise
            logger.warning("planner_sql_check_error", error=str(exc), error_type=type(exc).__name__)
            return ""

    async def _assess(self, sub_question: SubQuestion, ctx: AccumulatedContext) -> tuple[bool, str]:
        """Run the Sufficiency_Check and obtain the agent's grounded best-guess.

        Prefers the planner's richer ``assess`` method, which returns
        ``(sufficient, working_answer)`` in one call — the working answer is the
        decision agent's current best answer grounded ONLY in the gathered context.
        Falls back to the bool-only ``check_sufficiency`` (with an empty working
        answer) for planners that do not implement ``assess`` (e.g. scripted test
        fakes). Never raises: any planner error degrades to ``(False, "")`` so the
        loop continues under the budget/step caps.
        """
        planner = self._planner
        # Cleared before the call, as for propose: only a parsed reply writes it.
        ctx.last_stop_signals = None
        assess = getattr(planner, "assess", None)
        if callable(assess):
            try:
                sufficient, working_answer = await assess(sub_question=sub_question, context=ctx)
                return bool(sufficient), working_answer or ""
            except Exception as exc:  # noqa: BLE001 - controller must never raise
                logger.warning("planner_assess_error", error=str(exc), error_type=type(exc).__name__)
                return False, ""
        try:
            return bool(await planner.check_sufficiency(sub_question=sub_question, context=ctx)), ""
        except Exception as exc:  # noqa: BLE001 - controller must never raise
            logger.warning("planner_sufficiency_error", error=str(exc), error_type=type(exc).__name__)
            return False, ""

    def _select_decision(self, candidates: list[PlannerDecision]) -> PlannerDecision | None:
        """Select the most-preferred candidate, enforcing the hard preference ordering.

        Returns ``None`` when the planner proposed nothing (no Tool selectable).
        Otherwise sorts the candidates by the hard preference rank
        (strategy < template < ad-hoc) with a STABLE sort so ties preserve the
        planner's own ordering, and returns the first. Because the sort is the
        controller's own, the preference holds regardless of the order the planner
        returned the candidates.
        """
        if not candidates:
            return None
        return sorted(candidates, key=self._preference_rank)[0]

    @staticmethod
    def _attempt_signature(decision: PlannerDecision) -> str:
        """A stable signature of an approach, for escalation-aware repeat detection.

        Two steps count as "the same approach" when they invoke the same tool with
        the same inputs. Inputs are serialized deterministically (sorted keys) so a
        re-proposed identical step matches regardless of dict ordering. This is used
        only to decide whether a fruitless step is a REPEAT (counts against the
        no-progress streak) or a NOVEL escalation (does not).
        """
        import json

        try:
            inputs_key = json.dumps(decision.inputs, sort_keys=True, default=str)
        except (TypeError, ValueError):
            inputs_key = repr(sorted((str(k), str(v)) for k, v in (decision.inputs or {}).items()))
        return f"{decision.tool_name}|{inputs_key}"

    @staticmethod
    def _preference_rank(decision: PlannerDecision) -> int:
        """Rank a decision for the preference sort (lower = more preferred)."""
        if decision.is_ad_hoc:
            return _RANK_AD_HOC
        if decision.tool_name.startswith(_STRATEGY_PREFIX) or decision.tool_name in _STRATEGY_RANK_TOOLS:
            return _RANK_STRATEGY
        return _RANK_TEMPLATE

    def _apply_ontology_edge_filter(
        self, decision: PlannerDecision, ctx: AccumulatedContext, clock: BudgetClock, trace: Any
    ) -> PlannerDecision:
        """Constrain a decision's traversal edge types by the resolved ontology.

        When the ontology is resolved (cached on ``ctx``) and the decision carries a
        non-empty ``edge_types`` list, apply the configured mode:

        - ``soft_prior`` (default): keep ALL requested edge types but REORDER them so
          ontology-known ones come first (the ontology is a preference, not a gate).
          Nothing is dropped, so edge types beyond the ontology's pruned subset — the
          majority of the graph's real predicates — still traverse. Returns a new
          decision only when the ordering actually changes.
        - ``strict``: keep only ontology edge types (the legacy allowlist), EXCEPT
          never strip to empty — if no requested edge type is in the ontology, keep
          the request unchanged (an empty traversal is a bug; an over-broad one is
          self-limiting).

        Membership is tested on the shared normalized form (``normalize_edge_type``),
        matching the traversal's own ``r.value`` normalization, so casing/separator
        differences never cause a spurious miss. Unchanged when the ontology is
        unresolved or the decision has no ``edge_types``.
        """
        if ctx.ontology is None:
            return decision
        edge_types = decision.inputs.get("edge_types")
        if not isinstance(edge_types, list) or not edge_types:
            return decision

        # Normalize both sides identically to the traversal template's r.value
        # normalization so membership is byte-for-byte reliable (lazy import keeps
        # module load toolkit-free; templates.py is dependency-free).
        from .templates import normalize_edge_type

        allowed_norm = {normalize_edge_type(e) for e in ctx.ontology.edge_types}
        in_ontology = [e for e in edge_types if normalize_edge_type(e) in allowed_norm]
        off_ontology = [e for e in edge_types if normalize_edge_type(e) not in allowed_norm]

        if self._ontology_edge_mode == "strict":
            # Allowlist, guarded against starvation: if nothing matched, keep the
            # original request rather than emptying it (which would trip the tool's
            # MIN_EDGE_TYPES bound and return a non-degraded empty result).
            if not in_ontology:
                trace.record(
                    "ontology_edge_filter",
                    "success",
                    clock.elapsed_ms(),
                    detail=f"strict: no requested edge in ontology; kept request (anti-starvation): {off_ontology}",
                    tool_used=decision.tool_name,
                )
                return decision
            if in_ontology == edge_types:
                return decision
            trace.record(
                "ontology_edge_filter",
                "success",
                clock.elapsed_ms(),
                detail=f"strict: excluded edge types absent from ontology: {off_ontology}",
                tool_used=decision.tool_name,
            )
            return replace(decision, inputs={**decision.inputs, "edge_types": in_ontology})

        # soft_prior: reorder ontology-known edges first, keep the rest. Nothing dropped.
        reordered = in_ontology + off_ontology
        if reordered == edge_types:
            return decision
        trace.record(
            "ontology_edge_filter",
            "success",
            clock.elapsed_ms(),
            detail=(
                f"soft_prior: {len(in_ontology)} ontology-preferred edge type(s) ordered first; "
                f"{len(off_ontology)} off-ontology edge type(s) retained: {off_ontology}"
            ),
            tool_used=decision.tool_name,
        )
        return replace(decision, inputs={**decision.inputs, "edge_types": reordered})

    def _maybe_cache_ontology(
        self, result: ToolResult, ctx: AccumulatedContext, clock: BudgetClock, trace: Any
    ) -> bool:
        """Cache a freshly-resolved ontology on the context; return newly-set.

        When ``result`` carries the determined ontology (an Ontology_Lookup_Tool
        success) and the request's ontology has not yet been resolved, store it on
        the shared context so the ontology-constrained edge filter
        and the planner's context summary can use it for the rest of the request,
        and record an ``ontology_resolved`` trace step. Returns ``True`` only when
        this call set a not-yet-known ontology, so the controller can treat that as
        progress rather than ``no_new_information``. A non-ontology result, or a
        repeat lookup once the ontology is already cached, returns ``False``.
        """
        if ctx.ontology is not None:
            return False
        # Lazy import keeps module load free of any tool implementation (and of
        # graphrag_toolkit), matching this module's import discipline.
        from .tools.ontology_tool import ontology_from_result

        ontology = ontology_from_result(result)
        if ontology is None:
            return False
        ctx.ontology = ontology
        trace.record(
            "ontology_resolved",
            "success",
            clock.elapsed_ms(),
            detail=f"{len(ontology.node_types)} node types, {len(ontology.edge_types)} edge types",
        )
        return True

    def _maybe_cache_present_edges(
        self, result: ToolResult, ctx: AccumulatedContext, clock: BudgetClock, trace: Any
    ) -> bool:
        """Cache edge-type predicates surfaced by a graph ``edge_types`` probe.

        When ``result`` carries ``edge_type`` items (from the graph tool's
        ``edge_types`` discovery mode), append the newly-seen raw predicate labels to
        ``ctx.present_edge_types`` (preserving frequency order, dropping dups) so the
        planner can propose them for an ``edge_typed`` traversal even when the pruned
        ontology omits them. Returns ``True`` when at least one NEW predicate was
        learned (so the controller treats the probe as progress). A result with no
        edge-type items, or only already-known predicates, returns ``False``.
        """
        edges = [
            item.get("edge", "")
            for item in getattr(result, "items", ()) or ()
            if isinstance(item, dict) and item.get("type") == "edge_type" and item.get("edge")
        ]
        if not edges:
            return False
        known = set(ctx.present_edge_types)
        fresh = [e for e in edges if e not in known]
        if not fresh:
            return False
        ctx.present_edge_types.extend(fresh)
        trace.record(
            "present_edges_discovered",
            "success",
            clock.elapsed_ms(),
            detail=f"{len(fresh)} new graph predicate(s) available for traversal: {fresh[:10]}",
        )
        return True

    def _enqueue_branches(
        self,
        result: ToolResult,
        sub_question: SubQuestion,
        queue: deque,
        clock: BudgetClock,
        trace: Any,
    ) -> None:
        """Open an Exploration_Branch per surfaced direction, under the fan-out cap.

        Each ``produced_directions`` entry is a candidate direction the result
        surfaced (e.g. one discovered competitor). The controller opens a branch
        for each, appending the derived Sub_Question to the shared session queue,
        but only while the aggregate fan-out cap has budget — ``try_open_branch``
        returns ``False`` once the cap is reached, at which point no further
        branches are opened this step.
        """
        for direction in result.produced_directions:
            if not direction:
                continue
            if not clock.try_open_branch():
                # Fan-out cap reached — stop opening branches.
                trace.record(
                    "exploration_branch",
                    "skipped",
                    clock.elapsed_ms(),
                    detail=f"fan-out cap reached; not opening branch {direction!r}",
                )
                break
            branch = ExplorationBranch(
                seed=direction,
                parent_question=sub_question.text,
                reason=f"surfaced from {sub_question.text[:60]!r}",
            )
            queue.append(branch.to_sub_question())
            trace.record("exploration_branch", "success", clock.elapsed_ms(), detail=direction[:120])

    async def _invoke_with_timeout(
        self,
        tool: Tool,
        inputs: dict[str, Any],
        namespace: str,
        clock: BudgetClock,
        *,
        tool_context: dict | None = None,
    ) -> tuple[ToolResult | None, str, int]:
        """Invoke ``tool`` under the deadline-aware per-Tool timeout, never raising.

        Returns ``(result, status, duration_ms)`` where ``status``
        is ``"success"`` with a :class:`ToolResult`, ``"timeout"`` when the
        invocation did not return within that window, or ``"error"`` when it raised.
        A non-success status yields a ``None`` result; the caller records the
        degraded source and continues the loop. Scoped to ``namespace``.
        """
        start = time.perf_counter()
        timeout_s = clock.tool_deadline_s(self._per_tool_timeout_s)
        # A null optional field is the same as leaving it out (see validate_inputs).
        inputs = {k: v for k, v in inputs.items() if v is not None}
        try:
            result = await asyncio.wait_for(
                tool.invoke(namespace=namespace, **(tool_context or {}), **inputs),
                timeout=timeout_s,
            )
            ms = int((time.perf_counter() - start) * 1000)
            return result, "success", ms
        except TimeoutError:
            ms = int((time.perf_counter() - start) * 1000)
            logger.warning("tool_invocation_timeout", tool=tool.name, timeout_s=timeout_s)
            return None, "timeout", ms
        except AccessDeniedError:
            # The ONE exception to "the controller never raises": an
            # authorization denial is not a retrieval failure. Degrading a 403 into a
            # degraded-source "error" would let the session answer 200 with an empty
            # result, hiding a misconfigured grant behind a plausible "no data found".
            # Every other consumer of the same engine propagates it, so we do too.
            raise
        except Exception as exc:  # noqa: BLE001 - controller must never raise
            ms = int((time.perf_counter() - start) * 1000)
            logger.warning(
                "tool_invocation_error",
                tool=tool.name,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            return None, "error", ms
