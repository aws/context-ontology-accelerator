# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 2 pluggable strategy architecture for structured query resolution.

Provides a Protocol-based extension point so the orchestrator can run
multiple structured-query strategies (Ontop VKG, direct NL-to-SQL, future
strategies) with configurable execution policies (sequential, parallel).

Usage::

    # Order is SEMANTIC: earlier strategies win ties (see _resolve_parallel).
    tier = StructuredQueryTier(strategies=[OntopStrategy(...), NLtoSQLStrategy(...)])
    result = await tier.resolve(query, namespace, context, option="best")
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

import structlog
from coa_common.constants import StructuredBackend

from ..exceptions import AccessDeniedError, AmbiguousReferenceError
from ..step_ids import StepId
from ..trace import TraceCollector
from .unmapped_terms import DECLINED

if TYPE_CHECKING:
    from ..deadline import Deadline
    from ..tier1.metric_resolver import DeclinedMetricContext

logger = structlog.get_logger(__name__)


class StrategyOption(StrEnum):
    """Strategy selection values — used by client (options.strategy) and internally."""

    BEST = "best"  # Parallel: run both, return highest confidence
    ONTOP = "ontop"  # Only Ontop / identifies ontop strategy
    NL_TO_SQL = "nl_to_sql"  # Only NL→SQL / identifies nl_to_sql strategy
    ONTOP_FIRST = "ontop_first"  # Sequential: Ontop → NL→SQL fallback
    NL_TO_SQL_FIRST = "nl_to_sql_first"  # Sequential: NL→SQL → Ontop fallback
    DEEP_REASONING = "deep-reasoning"  # Only the bounded tool-use agent (opt-in; never a fallback)
    NL_TO_SPARQL = "nl_to_sparql"  # Only NL→SPARQL against an RDF_SPARQL source / identifies the graph strategy


DEFAULT_STRATEGY = StrategyOption.NL_TO_SQL_FIRST

LEGACY_STRATEGY_ALIASES = {"agentic": StrategyOption.DEEP_REASONING}
"""Pre-rename ``options.strategy`` spellings still accepted.

``deep-reasoning`` was called ``agentic`` before the rebrand. Dropping the old
spelling would not 400 — it would fall out of
``Orchestrator._EXPLICIT_STRATEGY_OPTIONS`` and silently resolve to
``DEFAULT_STRATEGY``, running the cheap single-shot fallback chain while the caller
believed it had pinned the agent. Remove once callers are migrated.

Note ``options.mode="deep-reasoning"`` (``coa_serve.mode``) is a DIFFERENT knob on a
different axis: it replaces the whole T1→T2→T3 cascade with the Tier-3 reasoning
loop, whereas this selects which Tier-2 engine answers a structured query. Both were
called "agentic" before the rebrand and both are now "deep reasoning"; ``mode``
versus ``strategy`` is what distinguishes them.
"""


# The one engine rejection the trace names, as a fixed client-safe code. The raw
# engine message never leaves the server: it can echo an ARN or other internal
# resource name (CWE-209).
FEDERATION_INVALID_IDENTIFIER = "FEDERATION_INVALID_IDENTIFIER"
FailureCategory = Literal["FEDERATION_INVALID_IDENTIFIER"]

# Athena federation's rejection of a table or column name it cannot address
# (non-ASCII, punctuation, a space), raised even for double-quoted names. The
# full phrase is matched so another "Unsupported Federation Resource" reason is
# not mislabelled as an identifier problem.
_FEDERATION_IDENTIFIER_MARKER = "unsupported federation resource - invalid table or column names"


def classify_engine_error(exc: BaseException) -> FailureCategory | None:
    """Map a query-execution failure onto a client-safe category, or ``None``.

    The message is read only to choose the fixed label; it is never returned.
    """
    if _FEDERATION_IDENTIFIER_MARKER in str(exc).lower():
        return FEDERATION_INVALID_IDENTIFIER
    return None


def normalize_strategy_option(value: object) -> object:
    """Map a pre-rename ``options.strategy`` spelling onto its current member.

    Returns ``value`` unchanged when it is not a known legacy spelling, including
    for non-string input — ``options`` is caller-controlled, so an unhashable value
    must not raise here.
    """
    if isinstance(value, str):
        return LEGACY_STRATEGY_ALIASES.get(value, value)
    return value


@dataclass
class StrategyResult:
    """Unified result from any Tier 2 strategy."""

    sql: str
    rows: list[dict]
    columns: list[str]
    confidence: float
    strategy_name: str  # StrategyOption value
    trace_steps: list[dict]
    ontop_assembly: bool = False  # True = use ontop assembler (includes sparql, ontology_version)
    data_source_id: str = ""
    row_count: int = 0
    truncated: bool = False
    sparql: str = ""  # SPARQL generated (Ontop / NL→SPARQL); empty for NL→SQL
    # Version of the ontology the VKG executed against (owl:versionInfo, read
    # off the VKG translate response). Empty when the strategy has no VKG leg
    # or the service could not name one.
    ontology_version: str = ""
    retrieved_tables: list[str] = field(default_factory=list)
    expanded_tables: list[str] = field(default_factory=list)
    name_findings: list[dict[str, Any]] = field(default_factory=list)
    empty_answer: bool = False
    # How many of the names the query tests have no finding (a pattern, a partial test, a name not looked up or not
    # completely): an empty answer is certainly due to its names only when there is none (name_lookup.NameChecks).
    names_unchecked: int = 0
    # True when the VKG's translation reads no table (``reads_no_table`` in
    # tier2/ontop/vkg_translator.py): Ontop's no-mapping placeholder, which answers
    # nothing. Set by the Ontop strategy only (see ``is_degenerate_result``).
    no_table: bool = False


@dataclass(frozen=True)
class StrategyDeclined:
    """A strategy's writer replied that the schema cannot answer the question.

    Its prompt listed the namespace's terms that no table maps (``tier2/unmapped_terms.py``),
    and the question asks about one of them or about something else the schema does not
    hold. Not an answer: the chain records a failed step with the reason
    ``cannot_answer`` and goes on to the next strategy, then Tier 3.
    """

    strategy_name: str


# A strategy result with zero rows is accepted as a truthful "no data" answer
# ONLY when the strategy was confident in its query. Below this confidence, an
# empty result is more likely a bad query than a genuinely empty answer, so we
# fall through to the next strategy (and ultimately Tier 3) instead of stopping.
EMPTY_RESULT_CONFIDENCE_FLOOR = 0.3


@dataclass
class StrategyContext:
    """Shared context passed to all strategies during resolution."""

    embedding: list[float] | None = None
    profile: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    trace: TraceCollector = field(default_factory=TraceCollector)
    model_id: str | None = None
    # Request-scoped time budget. None means "no deadline threaded" — strategies
    # then fall back to their fixed internal timeouts, so an
    # unwired call site degrades safely instead of erroring.
    deadline: Deadline | None = None
    # The governed metric Tier-1 matched but declined to execute, when its
    # residual-qualifier gate fired. None on every other path (no match, a clean
    # Tier-1 hit, or a caller that starts at Tier 2). Carries the authored formula
    # forward so Tier 2 extends the business's definition instead of reinventing it.
    declined_metric: DeclinedMetricContext | None = None
    # Set by a strategy when the engine rejected its statement for a reason the
    # user can act on (see classify_engine_error). The tier records it on the
    # all-failed path so the UI can say why no structured answer came back.
    last_failure_category: FailureCategory | None = None
    # Whether the caller may see the namespace's schema (the includeDebugInfo gate with the viewSource or viewOntology
    # right): trace details that name schema terms (the name check's properties, classes and IRIs) carry them only
    # then. False fails closed.
    schema_visible: bool = False
    # The confidence floor the chain applies to empty-result rejection and to the
    # low-confidence deferral. Set from TIER2_CONFIDENCE_FLOOR only by the
    # orchestrator's ``_run_tier2``; every other context keeps the 0.3 default.
    confidence_floor: float = EMPTY_RESULT_CONFIDENCE_FLOOR
    # Set by the chain: how many results it set aside as ``empty_low_confidence``,
    # so ``_run_tier2`` can log why Tier 2 returned nothing.
    low_confidence_rejections: int = 0


def name_catalog(options: dict[str, Any]) -> bool:
    """Use optional class catalogs only when this request or deployment explicitly enables them."""
    value = options.get("nameCatalog")
    if isinstance(value, bool):
        return value
    return os.environ.get("SERVE_NAME_CATALOG_DEFAULT", "").strip().lower() in ("true", "1", "yes")


@runtime_checkable
class StructuredQueryStrategy(Protocol):
    """Protocol for a pluggable Tier 2 strategy."""

    name: str
    # The structured backends whose classes this strategy can answer; the runner's
    # fallback chains keep a strategy only when these meet the namespace's backends.
    supported_backends: frozenset[StructuredBackend]

    async def resolve(
        self, query: str, namespace: str, context: StrategyContext
    ) -> StrategyResult | StrategyDeclined | None:
        """Resolve a query with this strategy: a result, a decline, or None on a miss."""
        ...


_PARALLEL_STRATEGY_TIMEOUT_S = 90

# Ceiling on rows returned to a caller. `_inject_limit` pushes this value into the
# SQL as a LIMIT (bounding the server-side scan) and `_get_results` pages up to it,
# so both move together. Capped at 10_000 because the result set is serialized as
# JSON across the Context Manager -> MCP -> client boundary with no payload guard.
MAX_RESULT_ROWS = 10_000


def capped_max_rows(options: dict[str, Any]) -> int:
    """Cap maxResults to the system maximum."""
    return min(options.get("maxResults", MAX_RESULT_ROWS), MAX_RESULT_ROWS)


# Upper bound on user-provided evidence/hint text folded into a generation prompt.
# Keeps token spend + prompt-injection surface bounded regardless of what the
# caller passes. Overridable via SERVE_EVIDENCE_MAX_CHARS for hard datasets.
_DEFAULT_EVIDENCE_MAX_CHARS = 500


def capped_evidence(evidence: str) -> str:
    """Truncate user-provided evidence to the configured character cap."""
    try:
        limit = max(0, int(os.environ.get("SERVE_EVIDENCE_MAX_CHARS", str(_DEFAULT_EVIDENCE_MAX_CHARS))))
    except (TypeError, ValueError):
        limit = _DEFAULT_EVIDENCE_MAX_CHARS
    return (evidence or "")[:limit]


# Empirically-ordered strategy precedence for parallel ("best") selection.
# LOWER number wins. Ordered by measured reliability on the 22-query TPC-H
# benchmark, NOT by architectural authority:
#     nl_to_sql  mean_f1 0.590, execution_rate 1.00
#     ontop      mean_f1 0.055, execution_rate 0.41
# Revisit this table when the VKG path improves — it is a statement about the
# current implementation, not about which approach is better in principle.
#
# nl_to_sparql only ever competes in a namespace that has a graph source, where it
# is the only strategy that can see graph classes; it ranks ahead of ontop, matching
# the fallback-chain order (nl_to_sql → nl_to_sparql → ontop).
_STRATEGY_PRECEDENCE: dict[str, int] = {
    StrategyOption.NL_TO_SQL: 0,
    StrategyOption.NL_TO_SPARQL: 1,
    StrategyOption.ONTOP: 2,
}

# Options that pin exactly one strategy by name.
_PINNABLE_STRATEGIES: frozenset[str] = frozenset(
    {StrategyOption.DEEP_REASONING, StrategyOption.ONTOP, StrategyOption.NL_TO_SQL, StrategyOption.NL_TO_SPARQL}
)

# Backends assumed for a namespace whose backends the caller did not supply: SQL,
# the only backend that existed before graph sources — so old callers keep their
# behaviour.
_DEFAULT_BACKENDS: frozenset[StructuredBackend] = frozenset({StructuredBackend.SQL})


def _strategy_precedence(strategy_name: str) -> int:
    """Rank a strategy for deterministic tie-breaking (lower wins)."""
    return _STRATEGY_PRECEDENCE.get(strategy_name, len(_STRATEGY_PRECEDENCE))


def is_degenerate_result(result: StrategyResult) -> bool:
    """True when a strategy returned Ontop's no-mapping placeholder (``StrategyResult.no_table``).

    Ontop answers SPARQL that matches no R2RML mapping with ``SELECT 1 AS uselessVariable
    FROM (SELECT 1) AS tdummy``: a syntactically valid query carrying no data. It was
    returned with confidence 0.73 in benchmarking, so neither the row count nor the
    confidence flags it. Distinct from `is_low_confidence_empty`: this fires regardless
    of confidence, because the translation read no table. Decided from the VKG's
    translation, not the SQL text or the result's columns: an ``ASK`` over a mapped class
    also selects only ``uselessVariable``, from that class's table, and is a real yes or
    no answer; a real query that merely holds a filler ``(SELECT 1 AS uselessVariable)
    tdummy`` table reads its own tables too, and is kept.
    """
    return result.no_table


# A refusal says which kind it is. RANGE: the question names a period the tables do not cover,
# so the tables are the authority and the refusal is final. FIELD: no column holds the measure,
# which a document may still answer, so the orchestrator lets it fall through to Tier 3 when the
# namespace has an unstructured source.
NOT_ANSWERABLE_RANGE = "range"
NOT_ANSWERABLE_FIELD = "field"
_NOT_ANSWERABLE_PREFIXES = {
    "NOT_ANSWERABLE_RANGE:": NOT_ANSWERABLE_RANGE,
    "NOT_ANSWERABLE_FIELD:": NOT_ANSWERABLE_FIELD,
}

# The only statement shape the writer is told to use for a refusal: a bare literal SELECT with
# one aliased column. Comments and a trailing semicolon are stripped before matching.
_NOT_ANSWERABLE_SQL_RE = re.compile(
    r"^select\s+'not_answerable_(?:range|field):(?:[^']|'')*'\s+as\s+\"?answer\"?$",
    re.IGNORECASE,
)
_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")


def is_bare_not_answerable_sql(sql: str | None) -> bool:
    """True when ``sql`` is exactly the writer's ``SELECT 'NOT_ANSWERABLE_…' AS answer`` refusal."""
    if not sql:
        return False
    flat = _SQL_LINE_COMMENT_RE.sub(" ", sql)
    flat = " ".join(flat.split()).rstrip(";").strip()
    return bool(_NOT_ANSWERABLE_SQL_RE.match(flat))


def _not_answerable_cell(result: StrategyResult) -> str | None:
    """The single ``answer`` cell of a bare-refusal result, or ``None`` when it is not one.

    A refusal is exactly one row with one ``answer`` cell, produced by a bare literal
    ``SELECT '...' AS answer`` statement. All of that must hold, so a real data row whose
    value happens to start with the prefix is not taken for a refusal. The kind and the
    reason are both read from this cell.
    """
    if len(result.rows) != 1 or not is_bare_not_answerable_sql(result.sql):
        return None
    first = result.rows[0]
    if isinstance(first, dict):
        if len(first) != 1:
            return None
        key, value = next(iter(first.items()))
        if str(key).lower() != "answer":
            return None
    elif isinstance(first, (list, tuple)):
        if len(first) != 1:
            return None
        value = first[0]
    else:
        return None
    return value if isinstance(value, str) else None


def not_answerable_kind(result: StrategyResult) -> str | None:
    """The refusal kind (``range`` or ``field``) when a strategy answered that the data cannot answer.

    The refusal is exactly one row with one ``answer`` cell that starts with
    ``NOT_ANSWERABLE_RANGE:`` or ``NOT_ANSWERABLE_FIELD:``, produced by a bare literal
    ``SELECT '...' AS answer`` statement. All three must hold, so a real data row whose value
    happens to start with the prefix is not taken for a refusal.

    The SQL writer is told to return this row for a period the tables do not cover or a measure
    no column holds, and the SPARQL path builds the same row. It wins only when no other strategy
    produced a real answer (see ``_resolve_parallel``). Whether the confidence floor keeps it
    depends on the kind (see the orchestrator's Tier-2 gate). Returns None for anything else.
    """
    cell = _not_answerable_cell(result)
    if cell is None:
        return None
    text = cell.lstrip()
    for prefix, kind in _NOT_ANSWERABLE_PREFIXES.items():
        if text.startswith(prefix):
            return kind
    return None


def not_answerable_reason(result: StrategyResult) -> str:
    """The refusal's plain-text reason, with the ``NOT_ANSWERABLE_<KIND>:`` prefix removed.

    This is what a refusal shows the user instead of the raw sentinel row: the writer's
    own explanation of why the tables cannot answer. Returns the cell unchanged if it
    carries no known prefix, and ``''`` when the result is not a refusal — callers gate
    on :func:`not_answerable_kind` first, so the empty string is only a defensive fallback.
    """
    cell = _not_answerable_cell(result)
    if cell is None:
        return ""
    text = cell.lstrip()
    for prefix in _NOT_ANSWERABLE_PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix) :].strip()
    return text.strip()


def is_not_answerable_result(result: StrategyResult) -> bool:
    """True when a strategy returned a refusal row of either kind (see ``not_answerable_kind``)."""
    return not_answerable_kind(result) is not None


# Rejection reason for an empty result below the confidence floor.
EMPTY_LOW_CONFIDENCE = "empty_low_confidence"


def is_low_confidence_empty(result: StrategyResult, floor: float = EMPTY_RESULT_CONFIDENCE_FLOOR) -> bool:
    """True when a result returned no rows AND the strategy had low confidence.

    Such a result is treated as a miss (fall through to the next strategy /
    Tier 3) rather than a final answer, since a low-confidence query that
    returns nothing is more likely wrong than genuinely empty. A confident
    empty result (>= floor) is kept as a valid "no data found" answer.
    """
    return result.row_count == 0 and result.confidence < floor


def _rejection_reason(result: StrategyResult, floor: float = EMPTY_RESULT_CONFIDENCE_FLOOR) -> str | None:
    """Why a strategy result cannot be the Tier 2 answer, or ``None`` when it can.

    The single admission rule for both the sequential and the parallel path, so
    the two cannot drift: a no-mapping placeholder query (``is_degenerate_result``)
    and a low-confidence empty result (``is_low_confidence_empty``) are misses that
    fall through to the next strategy, or to Tier 3 when none is left.
    """
    if is_degenerate_result(result):
        return "degenerate_no_mapping"
    if is_low_confidence_empty(result, floor):
        return EMPTY_LOW_CONFIDENCE
    return None


# Plain-language engine names for trace messages (never schema names).
_STRATEGY_LABELS = {
    StrategyOption.NL_TO_SQL: "NL→SQL",
    StrategyOption.NL_TO_SPARQL: "NL→SPARQL",
    StrategyOption.ONTOP: "Ontop",
    StrategyOption.DEEP_REASONING: "the SQL agent",
}


def strategy_label(strategy_name: str) -> str:
    """The plain-language name of a Tier-2 engine, for trace messages."""
    return _STRATEGY_LABELS.get(strategy_name, str(strategy_name))


def format_confidence(value: float) -> str:
    """A confidence or threshold as short text (0.15, 0.3, 0)."""
    return f"{round(value, 2):g}"


def format_rows(count: int) -> str:
    """``1 row`` / ``N rows``."""
    return f"{count} row" if count == 1 else f"{count} rows"


def rejection_message(result: StrategyResult, floor: float) -> str:
    """The trace message for an empty result set aside for low confidence (its own event only)."""
    return (
        f"{strategy_label(result.strategy_name)} returned no rows at confidence "
        f"{format_confidence(result.confidence)} (below {format_confidence(floor)}), "
        "so this result was set aside."
    )


def deferral_message(result: StrategyResult, floor: float) -> str:
    """The trace message for a low-confidence result kept as a fallback (its own event only)."""
    return (
        f"{strategy_label(result.strategy_name)} returned {format_rows(result.row_count)} at confidence "
        f"{format_confidence(result.confidence)} (below {format_confidence(floor)}); "
        "kept as a fallback in case no other Tier-2 engine answers."
    )


def _failed_step_id(strategy_name: str) -> str:
    """Trace step ID for an abandoned strategy, namespaced by its family."""
    families = {StrategyOption.NL_TO_SQL: "sql", StrategyOption.NL_TO_SPARQL: "sparql"}
    return f"t2.{families.get(strategy_name, 'vkg')}.failed"


def _record_failure_category(trace: TraceCollector, category: FailureCategory | None) -> None:
    """Record why Tier 2 produced no answer on one findable step, when known."""
    if category is not None:
        trace.record(StepId.T2_SQL_FAILED, "failed", 0, detail={"failureCategory": category})


class StructuredQueryTier:
    """Runs registered strategies with sequential fallback or parallel execution.

    Constructed once with the full strategy list. Call ``resolve()`` with an
    option to control per-request behavior (which strategies, sequential vs parallel).
    """

    def __init__(self, strategies: list[StructuredQueryStrategy]):
        """Store the ordered strategy list used for fallback/parallel resolution.

        Args:
            strategies: Registered Tier-2 strategies, in fallback priority order.
        """
        self._strategies = list(strategies)

    async def resolve(
        self,
        query: str,
        namespace: str,
        context: StrategyContext,
        *,
        option: str | StrategyOption = DEFAULT_STRATEGY,
        tier3_follows: bool = True,
        structured_backends: frozenset[StructuredBackend] | None = None,
    ) -> StrategyResult | None:
        """Execute strategies for the given option. Returns first successful result, or None.

        ``tier3_follows``: whether the caller tries something else when this returns None
        (the orchestrator asks Tier 3; the deep-reasoning planner picks another tool). The
        orchestrator passes False when no tier runs after Tier 2 (``tierOverride`` 1 or 2).
        The sequential chain then returns Ontop's no-mapping placeholder rather than None
        when nothing after it answered, as it did before the chain learned to skip it.

        ``structured_backends`` are the namespace's backends (``SourceComposition``);
        the fallback chains keep only strategies serving one of them. ``None`` means
        SQL.
        """
        strategies = self._strategies_for(option, structured_backends)
        if option == StrategyOption.BEST:
            return await self._resolve_parallel(query, namespace, context, strategies)
        return await self._resolve_sequential(query, namespace, context, strategies, tier3_follows=tier3_follows)

    def _strategies_for(
        self, option: str, structured_backends: frozenset[StructuredBackend] | None = None
    ) -> list[StructuredQueryStrategy]:
        """Select and order strategies based on the option and the namespace's backends.

        A pinned strategy runs as asked — caller intent is never overridden by
        backend selection. Every chain keeps only strategies whose backends meet the
        namespace's, in registration order: a SQL-only namespace never runs the
        SPARQL strategy, a graph-only one never runs the SQL ones, and a mixed one
        runs all of them, each gated to its own classes by the T-Box gate.
        """
        # Normalize here as well as in the orchestrator: a direct caller (test,
        # benchmark harness) reaching resolve(option=...) with the pre-rename
        # spelling must still get the agent, not the fallback chain.
        option = normalize_strategy_option(option)
        if option in _PINNABLE_STRATEGIES:
            # The deep-reasoning agent is opt-in only: it runs solely when pinned here,
            # never as a fallback in any of the sequential/parallel paths below.
            return [s for s in self._strategies if s.name == option]
        backends = structured_backends if structured_backends is not None else _DEFAULT_BACKENDS
        fallback = [
            s for s in self._strategies if s.name != StrategyOption.DEEP_REASONING and s.supported_backends & backends
        ]
        if option == StrategyOption.ONTOP_FIRST:
            # Stable sort: matching strategy moves to front; others keep insertion order.
            return sorted(fallback, key=lambda s: s.name != StrategyOption.ONTOP)
        if option == StrategyOption.NL_TO_SQL_FIRST:
            return sorted(fallback, key=lambda s: s.name != StrategyOption.NL_TO_SQL)
        # "best" or unrecognized — use all in configured order
        if option != StrategyOption.BEST:
            logger.debug("strategy_option_passthrough", option=option)
        return fallback

    async def _resolve_sequential(
        self,
        query: str,
        namespace: str,
        context: StrategyContext,
        strategies: list[StructuredQueryStrategy],
        *,
        tier3_follows: bool,
    ) -> StrategyResult | None:
        attempted: list[str] = []
        placeholder: StrategyResult | None = None
        # When the chain includes NL→SPARQL, a non-empty result below the floor does not
        # end it: the orchestrator discards it unless Tier 2 is pinned, so stopping on it
        # would starve NL→SPARQL. The best such result is kept and returned only when no
        # later strategy does better, so a pinned Tier 2 still gets an answer. Without
        # NL→SPARQL in the chain, that result ends it.
        defers = any(s.name == StrategyOption.NL_TO_SPARQL for s in strategies)
        deferred: StrategyResult | None = None
        for position, strategy in enumerate(strategies, start=1):
            attempted.append(strategy.name)
            try:
                result = await strategy.resolve(query, namespace, context)
                if isinstance(result, StrategyDeclined):
                    # The writer said the schema cannot answer it: no answer from this
                    # strategy, so the next one (then Tier 3) is asked, as for a miss.
                    logger.info("strategy_declined", strategy=strategy.name, attempted=attempted)
                    context.trace.record(
                        _failed_step_id(strategy.name),
                        "failed",
                        0,
                        detail={"strategy": strategy.name, "reason": DECLINED},
                    )
                    continue
                if result is not None:
                    # A no-mapping placeholder (Ontop's "SELECT 1 AS uselessVariable")
                    # carries no data even at high confidence, and a zero-row result
                    # from a low-confidence query is more likely a bad query than a
                    # true empty answer. Either falls through to the next strategy /
                    # Tier 3 rather than being returned as the final answer.
                    reason = _rejection_reason(result, context.confidence_floor)
                    if reason is not None:
                        if is_degenerate_result(result):
                            # The placeholder is kept in case neither the next strategy
                            # nor Tier 3 can run (see the end of the chain).
                            placeholder = placeholder or result
                            # A low-confidence answer kept earlier in the chain (``deferred``)
                            # is returned instead of the placeholder, so the placeholder then
                            # gets its failed step like any other it moved past.
                            if position == len(strategies) and not tier3_follows and deferred is None:
                                # Nothing runs after it: it is returned below with no
                                # failed step, as before.
                                continue
                        logger.info(
                            "strategy_result_rejected",
                            strategy=strategy.name,
                            reason=reason,
                            confidence=result.confidence,
                            attempted=attempted,
                        )
                        low_confidence = reason == EMPTY_LOW_CONFIDENCE
                        if low_confidence:
                            context.low_confidence_rejections += 1
                        context.trace.record(
                            _failed_step_id(strategy.name),
                            "failed",
                            0,
                            detail={
                                "strategy": strategy.name,
                                "reason": reason,
                                "confidence": result.confidence,
                            },
                            message=rejection_message(result, context.confidence_floor) if low_confidence else None,
                        )
                        continue
                    if defers and result.confidence < context.confidence_floor:
                        logger.info(
                            "strategy_low_confidence_deferred",
                            strategy=strategy.name,
                            confidence=result.confidence,
                            row_count=result.row_count,
                            attempted=attempted,
                        )
                        context.trace.record(
                            _failed_step_id(strategy.name),
                            "deferred",
                            0,
                            detail={
                                "strategy": strategy.name,
                                "reason": "low_confidence",
                                "confidence": result.confidence,
                            },
                            message=deferral_message(result, context.confidence_floor),
                        )
                        if deferred is None or result.confidence > deferred.confidence:
                            deferred = result
                        continue
                    logger.info(
                        "strategy_resolved",
                        strategy=strategy.name,
                        confidence=result.confidence,
                        row_count=result.row_count,
                        attempted=attempted,
                    )
                    return result
            except Exception as e:
                logger.warning(
                    "strategy_failed",
                    strategy=strategy.name,
                    error=type(e).__name__,
                    message=str(e)[:200],
                )
                if isinstance(e, (AccessDeniedError, AmbiguousReferenceError)):
                    # Terminal outcomes, not strategy misses: a policy denial (403)
                    # or an ambiguous-reference refusal (400) must reach the client.
                    raise
                # Record a visible step so the trace explains why this strategy
                # was abandoned and the next one tried (avoids silent transitions
                # when a strategy raises before recording its own failure step).
                context.trace.record(
                    _failed_step_id(strategy.name),
                    "failed",
                    0,
                    detail={"strategy": strategy.name, "error": type(e).__name__},
                )
                continue
        # A kept low-confidence answer still has rows; the placeholder answers nothing, so
        # the kept answer comes first.
        if deferred is not None:
            logger.info(
                "strategy_resolved_low_confidence",
                strategy=deferred.strategy_name,
                confidence=deferred.confidence,
                attempted=attempted,
            )
            return deferred
        if placeholder is not None and not tier3_follows:
            # Nothing else answered and nothing runs after Tier 2, so the placeholder is
            # the answer, as before the chain learned to skip it. A caller pinned to Ontop
            # (the workshop's REST API notebook) reads uselessVariable as a degraded answer.
            logger.info("strategy_degenerate_returned", strategy=placeholder.strategy_name, attempted=attempted)
            return placeholder
        logger.info("strategy_all_failed", attempted=attempted)
        _record_failure_category(context.trace, context.last_failure_category)
        return None

    async def _resolve_parallel(
        self, query: str, namespace: str, context: StrategyContext, strategies: list[StructuredQueryStrategy]
    ) -> StrategyResult | None:
        # Each parallel strategy gets isolated context to avoid shared-state races.
        per_strategy_contexts = [
            StrategyContext(
                embedding=context.embedding,
                profile=dict(context.profile),
                options=dict(context.options),
                trace=TraceCollector(),
                model_id=context.model_id,
                deadline=context.deadline,
                # Frozen dataclass, so the shared reference carries no race — and it
                # must be copied here or the parallel path silently loses the
                # governed definition the sequential path gets.
                declined_metric=context.declined_metric,
                confidence_floor=context.confidence_floor,
            )
            for _ in strategies
        ]

        async def _run_with_timeout(
            strategy: StructuredQueryStrategy, ctx: StrategyContext
        ) -> StrategyResult | StrategyDeclined | None:
            return await asyncio.wait_for(strategy.resolve(query, namespace, ctx), timeout=_PARALLEL_STRATEGY_TIMEOUT_S)

        results = await asyncio.gather(
            *[_run_with_timeout(s, ctx) for s, ctx in zip(strategies, per_strategy_contexts, strict=True)],
            return_exceptions=True,
        )

        # Re-raise terminal exceptions (see _resolve_sequential).
        for r in results:
            if isinstance(r, (AccessDeniedError, AmbiguousReferenceError)):
                raise r
            if isinstance(r, BaseException) and not isinstance(r, Exception):
                raise r

        errors = [
            (s.name, type(r).__name__, str(r)[:100])
            for s, r in zip(strategies, results, strict=True)
            if isinstance(r, Exception)
        ]
        if errors:
            logger.warning(
                "tier2_parallel_errors",
                errors=[{"strategy": n, "error": t, "message": m} for n, t, m in errors],
            )

        valid_with_ctx = [
            (r, ctx) for r, ctx in zip(results, per_strategy_contexts, strict=True) if isinstance(r, StrategyResult)
        ]
        # Keep only admissible results (see _rejection_reason): a no-mapping
        # placeholder or a low-confidence empty is a miss. If every candidate is
        # one, fall through to Tier 3 rather than returning a likely-wrong answer.
        # Each candidate is judged once; the log and the trace reuse that reason.
        floor = context.confidence_floor
        judged = [(r, ctx, _rejection_reason(r, floor)) for r, ctx in valid_with_ctx]
        acceptable = [(r, ctx) for r, ctx, reason in judged if reason is None]
        low_confidence_rejected = [r for r, _, reason in judged if reason == EMPTY_LOW_CONFIDENCE]
        context.low_confidence_rejections += len(low_confidence_rejected)
        if not acceptable:
            # A declined strategy gave no result: say why, as the sequential path does.
            for r in results:
                if isinstance(r, StrategyDeclined):
                    context.trace.record(
                        _failed_step_id(r.strategy_name),
                        "failed",
                        0,
                        detail={"strategy": r.strategy_name, "reason": DECLINED},
                    )
            if judged:
                logger.info(
                    "tier2_parallel_all_rejected",
                    candidates=[r.strategy_name for r, _, _ in judged],
                    reasons=[reason for _, _, reason in judged],
                )
                # Record a visible failure step per abandoned candidate so the
                # trace explains why Tier 2 fell through (mirrors the sequential
                # path); the per-strategy isolated traces are otherwise dropped.
                for r, _, reason in judged:
                    context.trace.record(
                        _failed_step_id(r.strategy_name),
                        "failed",
                        0,
                        detail={
                            "strategy": r.strategy_name,
                            "reason": reason,
                            "confidence": r.confidence,
                        },
                        message=rejection_message(r, floor) if reason == EMPTY_LOW_CONFIDENCE else None,
                    )
            # The isolated per-strategy traces are dropped when nothing wins, so
            # lift the category onto the caller's trace.
            category = next((c.last_failure_category for c in per_strategy_contexts if c.last_failure_category), None)
            _record_failure_category(context.trace, category)
            return None
        # Pick by deterministic precedence, not LLM self-reported confidence: model
        # self-assessments within noise of each other would swap the winner between
        # identical requests. Confidence is only an admission floor. The precedence
        # is empirical (NL→SQL measurably outperforms Ontop), not architectural.
        # A NOT_ANSWERABLE refusal ranks below every real answer, so another strategy's rows beat
        # it; it wins only when no strategy produced a real answer (it is then final).
        acceptable.sort(
            key=lambda pair: (
                is_not_answerable_result(pair[0]),
                _strategy_precedence(pair[0].strategy_name),
                -pair[0].confidence,
            )
        )
        winner, winner_ctx = acceptable[0]
        logger.info(
            "tier2_parallel_winner",
            strategy=winner.strategy_name,
            confidence=winner.confidence,
            selected_by="precedence",
            candidates=[{"strategy": r.strategy_name, "confidence": r.confidence} for r, _ in acceptable],
        )
        # Merge winner's trace steps into caller's trace (via record() so on_record callback fires for UI)
        for step in winner_ctx.trace.steps:
            context.trace.record(
                step.step,
                step.status,
                step.duration_ms,
                detail=step.detail,
                tool_used=step.tool_used,
                parallel_group=step.parallel_group,
                wall_ms=step.wall_ms,
                message=step.message,
            )
        # A candidate set aside as a low-confidence empty still says so, though another won.
        for r in low_confidence_rejected:
            context.trace.record(
                _failed_step_id(r.strategy_name),
                "failed",
                0,
                detail={"strategy": r.strategy_name, "reason": EMPTY_LOW_CONFIDENCE, "confidence": r.confidence},
                message=rejection_message(r, floor),
            )
        # Emit a synthetic step so the UI knows which strategy was chosen
        context.trace.record(StepId.T2_STRATEGY_SELECTED, "success", 0, detail={"strategy": winner.strategy_name})
        logger.info(
            "tier2_parallel_resolved",
            winner=winner.strategy_name,
            winner_confidence=winner.confidence,
            candidates=[
                {"strategy": r.strategy_name, "confidence": r.confidence, "row_count": r.row_count}
                for r, _ in valid_with_ctx
            ],
        )
        return winner
