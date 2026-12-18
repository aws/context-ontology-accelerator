# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Core orchestrator — sequential Tier 1 → 2 (strategy-based) → 3 resolution."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import inspect
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import cache
from typing import TYPE_CHECKING, Any, Protocol

import sqlglot
import structlog
from coa_common import ontology_vector_index_name
from coa_common.constants import URN_PREFIX, StructuredBackend
from sqlglot import exp

from . import routing_metrics
from .clients.athena import AthenaQueryExecutor
from .clients.base import LLMClient, QueryExecutor, VectorClient
from .clients.base import QueryResult as ClientQueryResult
from .clients.composite_executor import CompositeQueryExecutor, PreparedQueryPlan
from .clients.sources_registry import SourceComposition
from .composition import ANY_CITATION_TAG_RE
from .deadline import Deadline
from .exceptions import (
    AccessDeniedError,
    DataSourceUnavailableError,
    NamespaceNotFoundError,
    NamespaceScopeDeniedError,
    NoResultError,
    QueryRejectedError,
    ServeError,
    ValidationError,
)
from .identity import display_principal
from .llm_usage import LlmUsageTracker, current_tracker, start_tracked_task
from .mode import Mode, resolve_mode
from .preflight import RejectionCode, SystemPreflight
from .preflight.checks import invalid_pin
from .router import (
    CitedDocument,
    ExecutionPlan,
    InvalidTaskPlanError,
    Leg,
    PartResult,
    PlanKind,
    QuestionPart,
    RouteOutcome,
    Router,
    SqlSource,
    SqlSourceKind,
    TaskComposer,
    TaskPlanner,
    Tier,
    compose_task,
    join_parts,
    run_parallel,
    run_task,
)
from .router.clarify import clarification_result, interpretation_note, new_clarification_id
from .router.task import new_task_id
from .tier2.sql_firewall import NamespaceSQLScopeError, tables_visible_to

if TYPE_CHECKING:
    from coa_common.guardrail_screener import GuardrailScreener
    from spacy.tokens import Doc, Token

    from .clients.sources_registry import SourceComposition, SourcesRegistry
    from .deadline import Deadline
    from .shacl import RuntimeShaclValidator
    from .shacl.metrics import ShaclMetrics
    from .tier1.governed_route import GovernedOutcome, GovernedTier1
    from .tier1.graph import GraphTier1
    from .tier1.value_index import ValueResolverProvider
    from .tier2.skip import Tier2SkipEvaluator
    from .tier3.agentic.controller import ShaclHook
    from .tier3.agentic.retriever import AgenticRetriever
from coa_common.shacl import (
    MAX_SERIALIZED_WARNINGS,
    MAX_UNVALIDATED_COLUMNS,
    UNVERIFIED_SKIP_REASONS,
    SkipReason,
    Tier3GraphToRdf,
    ValidationOutcome,
    group_violations,
    merge_outcomes,
    rules_applied,
)

from .model_validation import validate_model_id as _validate_model_id
from .models import (
    FALLBACK_REASON_TIER2_LOW_CONFIDENCE,
    CitationModel,
    ConfidenceScore,
    DroppedResultModel,
    InvokeRequest,
    InvokeResponse,
    SqlSourceModel,
    StructuredRowModel,
    SubAnswerModel,
    SubQuestionModel,
    TaskPlanModel,
    TraceStep,
)
from .models import QueryResult as ApiQueryResult
from .namespace_language import current_label_preference
from .query_preview import is_preview, is_tier1_metric_preview, preview_response
from .response_assembler import ResponseAssembler
from .role_resolver import metric_allowed as _metric_allowed
from .schema_visibility import (
    SchemaVisibility,
    redact_refusal_reason,
    request_schema_visibility,
    resolve_schema_visibility,
    scrub_query_result,
)
from .step_ids import StepId
from .tier1 import fragment_serve, lexicon
from .tier1.graph import GraphOutcome
from .tier1.matcher import STAGES, Matcher, get_matcher
from .tier1.matcher.base import answering_as_asked, is_answering_as_asked
from .tier1.matcher.cascade import CascadeMatcher
from .tier1.metric_resolver import DeclinedMetricContext, MetricMatch, MetricResolver
from .tier1.metric_types import GRAPH_MATCH_SOURCE, QUERY_LANGUAGE_SPARQL, MetricDefinition
from .tier2.skip import Tier2SkipDecision
from .tier2.sparql.strategy import MetricSparqlAnswer, MetricSparqlRefusal
from .tier2.sql_firewall import FirewallResult, SQLFirewall
from .tier2.strategy import (
    DEFAULT_STRATEGY,
    EMPTY_RESULT_CONFIDENCE_FLOOR,
    NOT_ANSWERABLE_FIELD,
    StrategyContext,
    StrategyOption,
    StrategyResult,
    StructuredQueryTier,
    capped_max_rows,
    format_confidence,
    format_rows,
    normalize_strategy_option,
    not_answerable_kind,
    not_answerable_reason,
    strategy_label,
)
from .tier3.agentic.defaults import with_recommended_options
from .tier3.hybrid import (
    HybridEngine,
    HybridPlanDeps,
    IndexedReportReader,
    ReportConditionProbe,
    SqlCandidateSource,
)
from .tier3.knowledge_retriever import VECTOR_SEARCH_TIMEOUT_S, KnowledgeRetriever
from .tier3.synthesizer import extract_citations
from .trace import TraceCollector, client_error_detail

logger = structlog.get_logger(__name__)

_VALID_TIER_OVERRIDES = {1, 2, 3}

# Minimum budget (seconds) below which SHACL validation is skipped
# rather than started. Below this a pyshacl run + result parse cannot complete, so
# starting one only burns budget other steps need and still fails open. Matches the
# spirit of deadline._MIN_BUDGET_S without importing a private constant.
_SHACL_MIN_BUDGET_S = 0.25


# Rules are published only to the namespace-live ``latest/`` artifacts. The
# version a VKG reports ("v3", its deployed ontology snapshot) names a snapshot,
# which holds no rules, so SHACL always reads ``latest``.
_SHACL_LIVE_VERSION = "latest"


def _shacl_artifact_version(reported: str | None) -> str:
    """The artifact version SHACL reads: always the namespace-live ``latest``."""
    if reported and reported != _SHACL_LIVE_VERSION:
        logger.debug("shacl_reads_live_artifacts", reported_version=reported)
    return _SHACL_LIVE_VERSION


# The no-source plan's one-line answer, by the answer language's primary subtag
# (English when unknown). Serve content, like the clarification prose and the
# compound-join notes, each of which keeps its own per-language catalogue.
_NO_SOURCE_ANSWER: dict[str, str] = {
    "en": "No source in this namespace can answer this question.",
    "ja": "この名前空間にはこの質問に回答できるソースがありません。",
}


def _no_source_answer(language: str | None) -> str:
    """The no-source answer in ``language`` (BCP 47 primary subtag), else English."""
    primary = (language or "en").replace("_", "-").split("-", 1)[0].casefold()
    return _NO_SOURCE_ANSWER.get(primary, _NO_SOURCE_ANSWER["en"])


_FRAGMENT_RESOLVE_BUDGET_S = 15.0
"""Upper bound on the fragment path's pre-execution work (cold value index + matching).

A fixed bound, independent of the request deadline: like the legacy metric match, matching
does not consult the deadline. The deadline is read once, just before the composed query.
"""

# The Tier 1 SQL executors normally read at most 1000 rows. Reserve one for truthful paging on Athena and Redshift.
_MAX_EXAMPLE_PAGE = 999

# Most flagged result-row positions one validation step lists; the step also carries the exact total.
MAX_FLAGGED_ROWS = 1000


def _example_limit(examples: lexicon.MemberExamples | None, options: dict) -> int | None:
    return examples.limit(min(_MAX_EXAMPLE_PAGE, capped_max_rows(options))) if examples else None


def _fragment_preview_sql(resolution: fragment_serve.FragmentResolution, options: dict) -> str:
    limit = _example_limit(resolution.examples, options)
    if limit is None:
        return resolution.sql
    # Composed fragments use Trino SQL. Apply the same pure outer-limit transform as the executor.
    return AthenaQueryExecutor._inject_limit(resolution.sql, limit)


def _fragment_decline_context(
    declines: list[fragment_serve.FragmentDecline], profile: dict
) -> DeclinedMetricContext | None:
    """The governed fragment metrics Tier 1 recognised before declining, as Tier-2 context.

    Only metrics the principal's ``allowedMetrics`` grant permits are forwarded: a denied
    metric's definition must not reach the Tier-2 prompt (same rule as the legacy path).
    Dropped silently rather than raised — nothing was executed, and a loose recognition must
    not turn a question Tier 2 can answer into an access error.
    """
    seen: dict[str, MetricDefinition] = {}
    for d in (d for decline in declines for d in decline.recognised):
        if _metric_allowed(profile, d.metric_id, d.name):
            seen.setdefault(d.metric_id, d)
    if not seen:
        return None
    definitions = list(seen.values())
    sources = {d.data_source_id for d in definitions}
    return DeclinedMetricContext(
        metric_id="+".join(d.metric_id for d in definitions),
        metric_name="+".join(d.name for d in definitions),
        sql_template="\n\n".join(fragment_serve.describe_definition(d) for d in definitions),
        unhandled_qualifier="; ".join(dict.fromkeys(dec.reason for dec in declines if dec.recognised)),
        data_source_id=sources.pop() if len(sources) == 1 else "",
        match_source="fragment",
    )


_WITHHELD_REASON = "the question could not be shaped from the metrics this caller may read"


def _qualified_metric_ids(declined: DeclinedMetricContext | None) -> frozenset[str]:
    """The metric the legacy Tier 1 path declined for a qualifier it cannot apply, if any.

    Deep reasoning's ``metric_lookup`` runs a metric over its whole period, so offering
    it this metric invites an all-time value presented as the qualified answer.
    """
    if declined is None or not declined.metric_id or not declined.unhandled_qualifier:
        return frozenset()
    if declined.match_source in ("fragment", GRAPH_MATCH_SOURCE):
        return frozenset()
    return frozenset({declined.metric_id})


_UNVALIDATED_ANSWER_WITHHELD = (
    "The answer was withheld: blocking mode requires rule validation, "
    "and answers from the metric engine are not validated yet."
)


def _with_source_column_names(rows: list[dict], columns: list[str], sql: str | None) -> tuple[list[dict], list[str]]:
    """Rename the result columns ``sql`` renamed back to their source columns.

    ``SELECT status AS state`` returns a column ``state`` that maps to nothing, so
    its values would go unchecked. A plain column with an alias is read as the
    column it names. Anything else (an expression, a name another column already
    has, SQL that does not parse) keeps its returned name.
    """
    if not sql or not columns:
        return rows, columns
    try:
        tree = sqlglot.parse_one(sql)
    except Exception:  # noqa: BLE001 — unparseable SQL: keep the names
        return rows, columns
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None:
        return rows, columns
    renames: dict[str, str] = {}
    for projection in select.expressions:
        if isinstance(projection, exp.Alias) and isinstance(projection.this, exp.Column):
            source = projection.this.name
            if source and projection.alias and source != projection.alias:
                renames[projection.alias] = source
    renames = {a: s for a, s in renames.items() if a in columns and s not in columns}
    if not renames or len(set(renames.values())) != len(renames):
        return rows, columns
    new_columns = [renames.get(c, c) for c in columns]
    new_rows = [{renames.get(k, k): v for k, v in row.items()} for row in rows]
    return new_rows, new_columns


def _answer_columns(declared: list[str], rows: list[dict]) -> list[str]:
    """A Tier 1 answer's columns: the metric's declared ones, or the first row's keys when it declares none."""
    if declared:
        return declared
    return list(rows[0].keys()) if rows else []


def _grant_permits(profile: dict, d: MetricDefinition) -> bool:
    """Whether the caller's ``allowedMetrics`` grant permits ``d`` (the rule is ``_metric_allowed``)."""
    return _metric_allowed(profile, d.metric_id, d.name)


def _fragment_decline_detail(declines: list[fragment_serve.FragmentDecline], definitions: list, profile: dict) -> dict:
    """Why the fragment path declined, for the trace: each group's reason and the metrics it recognised.

    Text only, never SQL. Bound by the same ``allowedMetrics`` grant as the Tier-2 context: a
    recognised metric the grant denies is not listed, and a reason that names one is withheld.
    """
    denied = [d.name for d in definitions if not _grant_permits(profile, d)]
    reasons = [_WITHHELD_REASON if any(n in dec.reason for n in denied) else dec.reason for dec in declines]
    recognised = sorted({d.name for dec in declines for d in dec.recognised if _grant_permits(profile, d)})
    if not reasons:
        return {}
    detail = {"reason": "; ".join(dict.fromkeys(reasons)), "recognisedMetrics": recognised}
    capped = sorted({c for dec in declines for c in dec.capped})
    return {**detail, "valueIndexCapped": capped} if capped else detail


# The budget used for the parallel executor when a request carries no deadline
# (direct in-process callers); the serve entrypoint always supplies one. Matches
# the serve transport default so a compound/task request has the same wall budget
# a cascade request would.
_DEFAULT_RESOLVE_BUDGET_S = 120.0
# A routed structured plan runs the single-shot SQL writer first and the
# deep-reasoning SQL agent only when the writer's answer is weak ("writer_first"),
# or the agent straight away ("agent"). Weak is decided by _writer_answer_is_weak:
# no answer, no rows, a single row whose every value is zero or NULL (even at high
# confidence), or confidence below ``routed_sql_agent_below``. The writer answers most
# lookups in seconds; the agent takes 20-40 s. These routing switches, and the two
# below, are read and validated in config.py and passed to the Orchestrator:
# ``routed_exhaustive_deep`` passes the router's enumeration flag ("list every X") to
# a routed deep-reasoning plan; ``speculative_deep_reasoning`` starts deep reasoning
# alongside a top-level document answer that may hedge (more than half do) and
# cancels it when the standard answer is kept.

# Shown instead of a compound or task answer the serve output guardrail blocked.
# Serve content, like the no-source and compound-join catalogues, in both the
# web app's languages.
_OUTPUT_BLOCKED_ANSWER: dict[str, str] = {
    "en": "This answer was withheld because it did not pass a safety check.",
    "ja": "この回答は安全性チェックを通過しなかったため、表示されません。",
}


def _attach_rules_applied(detail: dict, outcome: ValidationOutcome) -> None:
    """Name, on a ``shacl_validate`` detail, each rule the run applied and how it fared.

    ``rulesApplied`` lists ``{name, result}`` (``passed`` / ``violated`` / ``not_checked``),
    capped, with ``rulesAppliedCount`` the true total. Absent when no applied rule carries a
    publish-time rule mark (artifacts published before rules were recorded on shapes).
    """
    applied, total = rules_applied(outcome)
    if applied:
        detail["rulesApplied"] = applied
        detail["rulesAppliedCount"] = total


def _drop_replaced_answer_faithfulness(steps: list[TraceStep]) -> None:
    """Remove the answer-faithfulness verdict from validation steps whose answer was replaced.

    The verdict compares one synthesized answer with the validation findings. When a
    later attempt's answer is returned instead, a verdict left on the earlier step
    would describe text the caller never sees, and the trace reader shows the first
    verdict it finds.
    """
    for ts in steps:
        if ts.step == StepId.SHACL_VALIDATE and isinstance(ts.detail, dict):
            ts.detail.pop("answerFaithfulness", None)


def _output_blocked_answer(language: str | None) -> str:
    """The guardrail-blocked answer in ``language`` (BCP 47 primary subtag), else English."""
    primary = (language or "en").replace("_", "-").split("-", 1)[0].casefold()
    return _OUTPUT_BLOCKED_ANSWER.get(primary, _OUTPUT_BLOCKED_ANSWER["en"])


def _all_zero_or_null(row: dict) -> bool:
    """Whether a result row has at least one value and every value is a numeric zero or NULL."""
    values = list(row.values()) if isinstance(row, dict) else []
    if not values:
        return False
    for value in values:
        if value is None:
            continue
        try:
            if float(str(value).strip().rstrip("%")) != 0.0:
                return False
        except ValueError:
            return False
    return True


@dataclass
class _TierAttempts:
    """What a routed single-tier plan has run so far, for its execution-error fallback.

    A plan handler escalates internally (a declined metric runs Tier 2, an empty
    Tier 2 runs deep reasoning), so an error can come from a later step than the
    planned tier. The fallback skips every tier already run, and deep reasoning if
    it already ran, and logs the tier that really raised (the last one recorded).
    ``part`` marks a compound part or task step, which never escalates to deep
    reasoning (it would outlast the shared budget, as the router already avoids).
    ``withheld_metrics`` keeps a Tier 1 qualifier decline for that fallback's deep
    reasoning (see ``_qualified_metric_ids``).
    """

    part: bool = False
    tiers: list[Tier] = field(default_factory=list)
    deep: bool = False
    withheld_metrics: frozenset[str] = frozenset()


def _with_governed_refusal(response: InvokeResponse, refusal: dict[str, Any] | None) -> InvokeResponse:
    """``response`` saying, in ``metadata.governedRefusal``, that a governed definition matched but was not evaluated.

    The refusal is the EvaluateMetrics route's own reply to this caller (code and message), so the answer reveals
    nothing the caller could not read by sending the call themselves.
    """
    if refusal is None:
        return response
    response.result.metadata = {**(response.result.metadata or {}), "governedRefusal": refusal}
    return response


@dataclass(frozen=True)
class Tier2Drop:
    """A Tier-2 result ``_run_tier2`` did not use because its confidence was below the threshold."""

    strategy: str
    confidence: float
    threshold: float
    row_count: int
    truncated: bool
    sql: str | None
    sparql: str | None


@dataclass
class _DropScope:
    """The Tier-2 drops of one ``resolve()`` call.

    ``surfaced`` holds the drops that may reach the caller as fallback fields (the
    cascade and the routed structured runner); ``pending`` holds every gate-drop
    trace step recorded under this call with its drop-time message, which the call
    completes with what produced its answer.
    """

    surfaced: list[Tier2Drop] = field(default_factory=list)
    pending: list[tuple[TraceStep, str]] = field(default_factory=list)


# Set by each resolve() call, so a nested part or task step keeps its own drops.
_DROP_SCOPE: ContextVar[_DropScope | None] = ContextVar("tier2_drop_scope", default=None)
# The request's deadline, set by each resolve() call that has one: deep reasoning reached from a path that does not
# thread it (the routed fallbacks) still stops within it instead of outrunning the request's timeout.
_REQUEST_DEADLINE: ContextVar[Deadline | None] = ContextVar("request_deadline", default=None)


def _drop_answer_source(result: ApiQueryResult | None, *, nested: bool) -> str:
    """What produced a ``resolve()`` call's answer, for its gate-drop trace messages."""
    if result is None:
        return "a later step"
    if result.execution_mode == "deep-reasoning":
        return "Deep Reasoning"
    tier = result.tier
    if tier == 3:
        return "Tier 3"
    if tier == 2:
        if (result.metadata or {}).get("strategy") == StrategyOption.DEEP_REASONING:
            return "the Tier-2 SQL agent"
        if nested and not result.result_rows:
            return "no structured answer for this part"
        return "another Tier-2 engine"
    if tier == 1:
        return "Tier 1"
    if tier == 0:
        return "the combined answer"
    return "a later step"


def _complete_drop_messages(scope: _DropScope, suffix: str, trace_steps: Sequence[TraceStep] = ()) -> None:
    """Append ``suffix`` to every pending gate-drop message of ``scope``.

    The trace collector's step objects are completed in place; ``trace_steps`` (a
    response's own trace) is completed too, for any step that is a copy.
    """
    for step, original in scope.pending:
        step.message = original + suffix
    originals = {original for _, original in scope.pending}
    for step in trace_steps:
        if step.step == StepId.T2_DROPPED and step.message in originals:
            step.message = step.message + suffix
    scope.pending.clear()


@dataclass(frozen=True)
class TierGating:
    """Which tiers source-composition gating has ruled out for a request.

    The default (all False) is the fail-open "skip nothing" state used on the
    override / unknown / no-registry paths.

    Note the granularity difference: ``skip_tier1`` / ``skip_tier2`` gate a whole
    tier, whereas ``skip_tier3_vector_search`` suppresses only Tier 3's vector
    sub-step (graph traversal + synthesis still run) — hence the longer name.
    """

    skip_tier1: bool = False
    skip_tier2: bool = False
    skip_tier3_vector_search: bool = False
    # Not a skip: which structured backends the namespace has, for Tier-2 strategy
    # selection. ``None`` (no registry / lookup failed) means the SQL default.
    structured_backends: frozenset[StructuredBackend] | None = None

    @classmethod
    def from_composition(cls, composition: SourceComposition, *, graph_tier1: bool = False) -> TierGating:
        """Map a namespace's source composition to tier skips.

        Tier 2 needs a structured source of either backend. Tier 1 needs a SQL one, or a
        graph one when graph Tier 1 is configured (``graph_tier1``): a graph-only namespace
        then keeps Tier 1 for graph Tier 1, while Tier 1's SQL steps check
        ``has_sql_backend``. Tier 3's vector search needs a DOCUMENTS-derived chunk index.
        """
        backends = composition.structured_backends or frozenset()
        tier1_backends = (
            {StructuredBackend.SQL, StructuredBackend.RDF_SPARQL} if graph_tier1 else {StructuredBackend.SQL}
        )
        return cls(
            skip_tier1=not backends & tier1_backends,
            skip_tier2=not backends,
            skip_tier3_vector_search=not composition.has_unstructured_source,
            structured_backends=backends,
        )

    @property
    def has_sql_backend(self) -> bool:
        """Whether the namespace has a SQL backend; unknown backends keep the SQL default."""
        return self.structured_backends is None or StructuredBackend.SQL in self.structured_backends

    @property
    def skipped(self) -> list[str]:
        """Tier labels that were gated out, for the ROUTING_SELECT trace detail."""
        return [
            label
            for label, skipped in (
                ("tier1", self.skip_tier1),
                ("tier2", self.skip_tier2),
                ("tier3_vector_search", self.skip_tier3_vector_search),
            )
            if skipped
        ]

    @property
    def any_skipped(self) -> bool:
        """Return whether any tier was gated out by source composition."""
        return bool(self.skipped)


@dataclass
class _CoreDeclines:
    """How Tier 1's deterministic stages left a question: the LLM fallback may try it only if all declined non-finally.

    A stage marks it when it refuses the question on purpose (a final decline, an ambiguity) or when it
    matched governed definitions, whether or not that match was then answered.
    """

    final: str = ""

    def close(self, reason: str) -> None:
        """Record why the LLM fallback may not try this question (the first reason wins)."""
        self.final = self.final or reason

    @property
    def open(self) -> bool:
        """Whether every deterministic stage declined non-finally."""
        return not self.final


class SparqlMetricRunner(Protocol):
    """Runs a SPARQL metric's query on its graph source (``SparqlStrategy.run_metric_query``)."""

    async def run_metric_query(
        self, sparql: str, namespace: str, data_source_id: str, *, profile: dict[str, Any] | None, timeout_s: float
    ) -> MetricSparqlAnswer | MetricSparqlRefusal:
        """The rows, or why the query was not run or did not answer; raises ``AccessDeniedError`` on a Cedar deny."""
        ...


def _stage(matcher_name: str) -> str:
    """How the trace names a matcher mode's stage to a reader ("spaCy (deterministic)", "LLM matcher")."""
    return STAGES.get(matcher_name, matcher_name)


def _matcher_name(matcher: Matcher) -> str:
    """How the trace and the metadata name a matcher mode (``spacy``, ``llm``)."""
    return getattr(matcher, "name", type(matcher).__name__)


# Least time worth spending on a hybrid plan's split and candidate query, and on the
# SQL agent's retry; below it the plan goes straight to deep reasoning.
_HYBRID_MIN_CANDIDATE_S = 5.0


def _failure_label(exc: BaseException) -> str:
    """The routing outcome for a plan that raised or was cancelled.

    A ``ServeError`` below 500 (denied, invalid, no result) is a client outcome the
    routed path re-raises on purpose; anything else is a server fault. The error
    class goes to the log record only (``with_kind``), never to the metric.
    """
    labels = routing_metrics.OutcomeLabel
    if isinstance(exc, asyncio.CancelledError):
        return labels.CANCELLED
    if isinstance(exc, ServeError) and exc.status_code < 500:
        return routing_metrics.with_kind(labels.CLIENT_ERROR, type(exc).__name__)
    return routing_metrics.with_kind(labels.EXCEPTION, type(exc).__name__)


def _record_unplanned(exc: BaseException, start: float, *, part: bool, routing: bool) -> None:
    """The one routing record of a request or part that ended before it had a plan.

    A part whose deadline ran out before it started or a client that went away (``cancelled``), a
    preflight rejection (``client-error``) or a lookup that raised (``exception``) never reaches
    ``_log_route``, so it is recorded here with no plan type: the ``routing_select`` log and the metric.
    ``start`` is when routing (or, before routing, the namespace lookup) began; ``route_ms`` is 0 before routing.
    """
    elapsed_ms = (time.perf_counter() - start) * 1000
    label = _failure_label(exc)
    outcome_name, _, error_kind = label.partition(":")
    logger.info("routing_select", plan_type=None, outcome=outcome_name, error_kind=error_kind or None, task_id=None)
    routing_metrics.record_routed(None, label, part=part, fast_path=False)
    routing_metrics.record_latency(None, route_ms=elapsed_ms if routing else 0.0, total_ms=elapsed_ms, part=part)


class Orchestrator:
    """Coordinates tiered query resolution (metric → structured → knowledge)."""

    def __init__(
        self,
        metric_resolver: MetricResolver,
        knowledge_retriever: KnowledgeRetriever,
        structured_query_tier: StructuredQueryTier,
        query_executor: QueryExecutor | None = None,
        bedrock_client: LLMClient | None = None,
        firewall: SQLFirewall | None = None,
        lexical_retriever_strategy: str | None = None,
        sources_registry: SourcesRegistry | None = None,
        tier2_skip_evaluator: Tier2SkipEvaluator | None = None,
        vector_client: VectorClient | None = None,
        oss_ontology_index: str | None = None,
        agentic_retriever: AgenticRetriever | None = None,
        tier3_deep_reasoning_default: bool = False,
        tier1_metric_timeout_s: int = 35,
        value_provider: ValueResolverProvider | None = None,
        fragment_matcher: Matcher | None = None,
        graph_tier1: GraphTier1 | None = None,
        shacl_validator: RuntimeShaclValidator | None = None,
        shacl_blocking: bool = False,
        shacl_block_on_skip: bool = True,
        shacl_validation_enabled: bool = True,
        shacl_timeout_s: int = 3,
        shacl_max_validation_rows: int = 5000,
        shacl_max_graph_triples: int = 20_000,
        shacl_executor_workers: int = 2,
        shacl_graph_validation_enabled: bool = True,
        shacl_dr_validation_enabled: bool = True,
        shacl_explain_guardrail_id: str = "",
        shacl_explain_guardrail_id_provider: Callable[[], str] | None = None,
        metrics: ShaclMetrics | None = None,
        router: Router | None = None,
        system_preflight: SystemPreflight | None = None,
        task_planner: TaskPlanner | None = None,
        task_composer: TaskComposer | None = None,
        output_screener: GuardrailScreener | None = None,
        hybrid_plan: HybridPlanDeps | None = None,
        routed_sql_mode: str = "writer_first",
        routed_sql_agent_below: float = 0.6,
        tier2_confidence_floor: float = EMPTY_RESULT_CONFIDENCE_FLOOR,
        routed_exhaustive_deep: bool = False,
        speculative_deep_reasoning: bool = True,
        hybrid_fallback_reserve_s: float = 35.0,
        governed_tier1: GovernedTier1 | None = None,
        sparql_metric_runner: SparqlMetricRunner | None = None,
    ):
        """Wire the per-tier resolvers and optional gating/skip helpers.

        Args:
            metric_resolver: Tier-1 pre-defined metric resolver.
            knowledge_retriever: Tier-3 knowledge retriever/synthesizer.
            structured_query_tier: Tier-2 structured-query (VKG / NL-to-SQL) tier.
            query_executor: Optional SQL executor shared across tiers.
            bedrock_client: Optional LLM client; supplies the default model id.
            firewall: SQLFirewall instance; defaults to a fresh one.
            lexical_retriever_strategy: Optional default lexical retriever strategy.
            sources_registry: Optional registry enabling source-composition tier gating.
            tier2_skip_evaluator: Optional evaluator that prunes Tier 2 for
                document-flavored queries in mixed namespaces.
            vector_client: Optional vector client for Tier-3 URI-hop seeding via
                multilingual ontology-concept vector search.
            oss_ontology_index: Optional AOSS ontology index name backing the
                Tier-3 seed-URI vector search.
            agentic_retriever: Optional deep-reasoning Tier-3 retriever. When present
                it can be engaged per-request (options.mode=="deep-reasoning") or as
                the deployment default; when None deep reasoning is unavailable.
            tier3_deep_reasoning_default: Whether deep reasoning is the deployment
                default for Tier 3 (set when
                config.tier3_strategy=="deep-reasoning").
            tier1_metric_timeout_s: Configured Tier-1 statement timeout (1..300).
            value_provider: Supplies the value lookup for the fragment (composed-
                metric) path per namespace. None disables that path; Tier-1 then
                uses only the legacy single-metric match.
            fragment_matcher: The fragment path's matcher mode (``tier1.matcher``);
                defaults to the deterministic spaCy matcher. For ``cascade`` its spaCy matcher runs in
                Tier 1's deterministic stages and its LLM matcher only after all of them declined
                non-finally (graph Tier 1, the fragment match, the governed-metric match).
            graph_tier1: Graph Tier 1, run first on a namespace with an
                RDF_SPARQL backend. None (``SERVE_GRAPH_TIER1`` off, or the metric function not configured) disables it.
            shacl_validator: Optional runtime SHACL validator; None = no-op.
            shacl_blocking: Default per-request blocking mode; overridable per
                request via options["shaclBlocking"].
            shacl_block_on_skip: When True (default) and blocking is in effect,
                a skip that leaves rows unverified (validator_error / timeout /
                saturated, row_cap, work_cap, dr_validation_disabled, or a
                partial run) withholds the whole result batch, with a visible
                warning on the trace. False passes rows through on such a skip.
            shacl_validation_enabled: Runtime kill switch; False skips validation
                entirely (skip reason ``disabled``).
            shacl_timeout_s: Per-call wall-clock bound on the pyshacl invocation.
            shacl_max_validation_rows: Circuit breaker; above this row count
                validation is skipped (``row_cap``).
            shacl_max_graph_triples: How many triples the Tier-3 graph check
                fetches (whole instances only).
            shacl_executor_workers: Size of the dedicated bounded SHACL thread pool.
            shacl_graph_validation_enabled: Namespace-graph check (default True).
                When False the Tier-3 graph validation (standard and Deep
                Reasoning) records a ``graph_validation_disabled`` skip and does
                no Neptune fetch. Row-path validation is unaffected.
            shacl_dr_validation_enabled: Deep-Reasoning row check (default True).
                When False the DR per-sub-result SHACL hook is not wired and a
                ``dr_validation_disabled`` skip is recorded. DR reasoning itself
                and the graph check are unaffected.
            shacl_explain_guardrail_id: Bedrock guardrail id applied to the opt-in
                denial-explanation generation call. Empty string = no guardrail.
            shacl_explain_guardrail_id_provider: Optional hot (TTL-refreshed) provider of
                the explain guardrail id; takes precedence over shacl_explain_guardrail_id
                when supplied so SSM edits apply without a redeploy.
            metrics: Optional SHACL EMF metrics sink; None disables metric emission.
            router: Optional intelligent router. When present, an unpinned request
                is resolved through one routed plan; when None, every request runs
                today's cascade unchanged.
            system_preflight: Optional deterministic system gate for the routed
                path (empty / gibberish / unknown namespace / invalid pin),
                fail-open; only consulted when a router is also configured.
            task_planner: Optional task planner. A routed TASK plan decomposes the
                question through it; without one a TASK plan runs deep reasoning.
            task_composer: Optional task composer. When present it writes one answer
                over a task plan's sub-answers; without one the per-step answer is
                returned.
            output_screener: Optional serve output guardrail. When present, a
                compound or task answer (assembled without a synthesis call, so it
                was not screened at generation time) is screened before it is
                returned; fail-open when absent or on a screener error.
            hybrid_plan: Optional hybrid-plan seams (question split, report
                reader, probe client). Without them a HYBRID plan runs deep
                reasoning, as before.
            routed_sql_mode: ``ROUTED_SQL_MODE`` (config.py): ``writer_first`` or ``agent``.
            routed_sql_agent_below: ``ROUTED_SQL_AGENT_BELOW``: writer confidence under
                which its answer is weak.
            tier2_confidence_floor: ``TIER2_CONFIDENCE_FLOOR``: Tier-2 confidence below
                which ``_run_tier2`` does not use a result, also applied by the strategy
                chain it runs. Other chains (the deep-reasoning structured tool) keep 0.3.
            routed_exhaustive_deep: ``ROUTED_EXHAUSTIVE_DEEP``: pass the enumeration flag
                to a routed deep-reasoning plan.
            hybrid_fallback_reserve_s: Seconds of the request a hybrid plan's
                candidate step leaves for the deep-reasoning fallback (deep
                reasoning's own time budget plus a margin).
            speculative_deep_reasoning: ``SPECULATIVE_DEEP_REASONING``: start deep
                reasoning alongside a document answer that may escalate.
            governed_tier1: Governed Tier 1: the shared matcher over the namespace's governed SQL and graph
                segments, answered through the EvaluateMetrics route. Run first; None disables it.
            sparql_metric_runner: Runs a SPARQL metric's query on its graph source (the SPARQL strategy, once
                it is built). None leaves a SPARQL metric unanswered: Tier 1 falls through.
        """
        self._metric_resolver = metric_resolver
        self._knowledge_retriever = knowledge_retriever
        self._structured_query_tier = structured_query_tier
        self._query_executor = query_executor
        self._bedrock_client = bedrock_client
        model_id = bedrock_client.model_id if bedrock_client else "unknown"
        self._assembler = ResponseAssembler(model_id=model_id)
        self._firewall = firewall or SQLFirewall()
        self._lexical_retriever_strategy = lexical_retriever_strategy
        self._sources_registry = sources_registry
        # Optional: prune Tier 2 for a document-flavored query in a MIXED namespace.
        # Only a SKIP decision prunes Tier 2; RUN/ABSTAIN run it as normal.
        self._tier2_skip_evaluator = tier2_skip_evaluator
        # Optional Tier-3 URI-hop seeding: an ontology-concept vector search resolves
        # seed URIs so graph traversal is not limited to the ASCII-only keyword branch.
        self._vector_client = vector_client
        self._oss_ontology_index = oss_ontology_index
        self._agentic_retriever = agentic_retriever
        self._tier3_deep_reasoning_default = tier3_deep_reasoning_default
        if not 1 <= tier1_metric_timeout_s <= 300:
            raise ValueError("tier1_metric_timeout_s must be in the range 1..300")
        self._tier1_metric_timeout_s = tier1_metric_timeout_s
        self._value_provider = value_provider
        matcher = fragment_matcher or get_matcher()
        # The model matcher's call is grounded against the catalog and the value index inside the matcher itself.
        if isinstance(matcher, CascadeMatcher):
            self._fragment_matcher: Matcher = matcher.primary
            self._llm_fallback: Matcher | None = matcher.fallback
        else:
            self._fragment_matcher = matcher
            self._llm_fallback = None
        self._graph_tier1 = graph_tier1
        self._governed_tier1 = governed_tier1
        self._sparql_metric_runner = sparql_metric_runner
        # Runtime SHACL validation of Tier-1/Tier-2 result rows. When None
        # the feature is absent (no shapes loader wired) — no extra work, no
        # behavior change. Default mode is non-blocking: validation emits
        # informational ConformanceWarnings and keeps all rows. `shacl_blocking`
        # is the per-service default for strict mode; a caller can also opt in
        # per-request via ``options['shaclBlocking']`` (see _resolve_blocking).
        # In blocking mode, _apply_shacl_blocking withholds rows carrying a
        # violation and records a ``shacl_blocking`` trace step.
        self._shacl_validator = shacl_validator
        self._shacl_blocking = shacl_blocking
        self._shacl_block_on_skip = shacl_block_on_skip
        self._shacl_validation_enabled = shacl_validation_enabled
        self._shacl_timeout_s = shacl_timeout_s
        self._shacl_max_validation_rows = shacl_max_validation_rows
        self._shacl_max_graph_triples = shacl_max_graph_triples
        self._shacl_metrics = metrics
        # Dedicated BOUNDED executor for the GIL-bound pyshacl/rdflib work (review
        # #3). Kept separate from asyncio's shared default thread pool so SHACL
        # validation can neither starve other blocking work nor grow unbounded.
        # Lazily created on first use so a validator-less orchestrator (and the
        # unit tests that never validate) pays nothing.
        self._shacl_executor: ThreadPoolExecutor | None = None
        self._shacl_executor_workers = shacl_executor_workers
        # Per-check switches (see ServiceConfig): one for the namespace-graph check,
        # one for the Deep-Reasoning row check. Row-path (Tier-1/Tier-2) validation
        # ignores both and stays on self._shacl_validation_enabled.
        self._shacl_graph_validation_enabled = shacl_graph_validation_enabled
        self._shacl_dr_validation_enabled = shacl_dr_validation_enabled
        # Bedrock guardrail applied to the opt-in SHACL denial-explanation call
        # (customer-facing generated text). Empty string = no guardrail configured.
        # A provider (hot, TTL-refreshed via GuardrailConfigProvider) takes
        # precedence when supplied, so an operator's SSM edit converges within the
        # provider TTL with no redeploy — matching the primary/retrieval guardrails.
        # The frozen string is retained as the fallback for callers/tests that do
        # not wire a provider.
        self._shacl_explain_guardrail_id = shacl_explain_guardrail_id
        self._shacl_explain_guardrail_id_provider = shacl_explain_guardrail_id_provider
        # Concurrency gate for SHACL validation, bounding in-flight validations to
        # the worker count. Constructed eagerly here: since Python 3.10 asyncio
        # primitives no longer bind to a running loop at construction, so this is
        # safe outside a loop and avoids any lazy check-and-create on the hot path.
        self._shacl_semaphore: asyncio.Semaphore = asyncio.Semaphore(max(1, shacl_executor_workers))
        # Optional intelligent router. When present, an unpinned request is resolved
        # through one routed plan (``resolve`` -> ``_execute_plan``); when None, every
        # request runs today's cascade (``_run_cascade``) unchanged, so an
        # orchestrator built without a router behaves exactly as before.
        self._router = router
        # Deterministic system gate run once per routed request (empty / gibberish /
        # unknown namespace / invalid pin), fail-open. Only consulted on the routed
        # path; the serve entrypoint's own existence check still runs first.
        self._system_preflight = system_preflight
        # Compound questions (``run_parallel`` + ``join_parts``) need neither; a TASK
        # plan needs the planner to decompose and, optionally, the composer to write
        # one answer. The output screener runs the serve guardrail over a compound or
        # task answer, which is assembled without a synthesis call (fail-open).
        self._task_planner = task_planner
        self._task_composer = task_composer
        self._output_screener = output_screener
        self._hybrid_plan = hybrid_plan
        self._routed_sql_mode = routed_sql_mode
        self._routed_sql_agent_below = routed_sql_agent_below
        self._tier2_confidence_floor = tier2_confidence_floor
        self._routed_exhaustive_deep = routed_exhaustive_deep
        self._speculative_deep_reasoning = speculative_deep_reasoning
        self._hybrid_fallback_reserve_s = hybrid_fallback_reserve_s

    def set_agentic_retriever(self, agentic_retriever: AgenticRetriever | None) -> None:
        """Set the deep-reasoning retriever, which ``main`` builds for the query path after the rest of serve."""
        self._agentic_retriever = agentic_retriever

    async def resolve(
        self,
        request: InvokeRequest,
        *,
        trace: TraceCollector | None = None,
        on_token: Callable[[str], Awaitable[None]] | None = None,
        conversation_history: list[dict[str, str]] | None = None,
        deadline: Deadline | None = None,
        authorization: str | None = None,
        nested: bool = False,
        task_step: bool = False,
        planned_part: QuestionPart | None = None,
    ) -> InvokeResponse:
        """Resolve a request, through the intelligent router when one is configured.

        With no router (or a pinned path, or a router error) the request runs
        today's cascade (:meth:`_run_cascade`) unchanged. Otherwise the request is
        resolved through exactly one routed plan: a system preflight, then the
        router's plan, then execution of that plan.

        Args:
            request: The inbound query request (question, namespace, options).
            trace: Optional trace collector; a new one is created when omitted.
            on_token: Optional async callback for streaming Tier-3 tokens.
            conversation_history: Optional prior turns for conversational context.
            deadline: Optional request-scoped time budget.
            authorization: The caller's bearer token, threaded through to the cascade
                and the routed plan's Tier-1 so graph Tier 1 can read with it.
            nested: True for a compound part or a task sub-question, which is never
                split or clarified again. Nested resolution is used by compound and
                task execution (a later wiring slice); unpinned top-level requests
                leave it False.
            task_step: True for a task sub-question (implies ``nested``): it runs on
                the tier its plan names, and a relevant document does not escalate
                it to deep reasoning.
            planned_part: For a compound part, the parent question's classification
                of it, so the part is not classified again when that verdict is complete.

        Returns:
            The assembled InvokeResponse. A top-level response after a Tier-2 result
            was dropped below the confidence threshold carries ``fallback``,
            ``fallbackReason`` and ``droppedResult``.
        """
        if trace is None:
            trace = TraceCollector()
        scope = _DropScope()
        token = _DROP_SCOPE.set(scope)
        deadline_token = _REQUEST_DEADLINE.set(deadline) if deadline is not None else None
        try:
            response = await self._resolve_impl(
                request,
                trace=trace,
                on_token=on_token,
                conversation_history=conversation_history,
                deadline=deadline,
                authorization=authorization,
                nested=nested,
                task_step=task_step,
                planned_part=planned_part,
            )
        except BaseException:
            # The error response carries no drop fields; the trace and the log keep the drop.
            _complete_drop_messages(scope, " The request then ended with an error.")
            raise
        finally:
            if deadline_token is not None:
                _REQUEST_DEADLINE.reset(deadline_token)
            _DROP_SCOPE.reset(token)
        source = _drop_answer_source(response.result, nested=nested)
        _complete_drop_messages(scope, f" The answer came from {source}.", response.result.trace or ())
        if not nested and scope.surfaced:
            self._attach_drop_fields(response.result, scope.surfaced[-1], request)
        return response

    def _attach_drop_fields(self, result: ApiQueryResult, drop: Tier2Drop, request: InvokeRequest) -> None:
        """Copy the request's last surfaced Tier-2 drop onto its response, with gated query text.

        Visibility fails open: if building the fields fails, the error is logged and
        the answer is returned without them.
        """
        try:
            include_sql = self._resolve_include_sql(request.options, request.namespace, request.profile)
            include_sparql = self._resolve_include_sparql(request.options, request.namespace, request.profile)
            dropped = DroppedResultModel(
                tier=2,
                strategy=str(drop.strategy),
                confidence=drop.confidence,
                threshold=drop.threshold,
                row_count=drop.row_count,
                truncated=drop.truncated,
                query_used=drop.sql if include_sql else None,
                sparql_generated=drop.sparql if include_sparql else None,
            )
        except Exception:  # noqa: BLE001 — the answer is never blocked by its drop fields
            logger.error("tier2_drop_fields_failed", namespace=request.namespace, exc_info=True)
            return
        result.fallback = True
        result.fallback_reason = FALLBACK_REASON_TIER2_LOW_CONFIDENCE
        result.dropped_result = dropped

    async def _resolve_impl(
        self,
        request: InvokeRequest,
        *,
        trace: TraceCollector,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        deadline: Deadline | None,
        authorization: str | None,
        nested: bool,
        task_step: bool,
        planned_part: QuestionPart | None,
    ) -> InvokeResponse:
        """The body of :meth:`resolve`, which wraps it to report Tier-2 drops once for every return path."""
        # No router wired → today's cascade, byte-for-byte. Every existing caller
        # (and every orchestrator built without a router) lands here.
        if self._router is None:
            return await self._run_cascade(
                request,
                trace=trace,
                on_token=on_token,
                conversation_history=conversation_history,
                deadline=deadline,
                authorization=authorization,
            )

        options = request.options
        # Validate a per-request model override once, before the router/cascade
        # split, so the routed path rejects a malformed or disallowed ``modelId``
        # with a 400 (the cascade validates it too, but the routed tiers never did,
        # so an unpinned request could reach any model the serve role can invoke).
        model_id_override = options.get("modelId")
        if model_id_override:
            _validate_model_id(model_id_override)
        namespace = request.namespace
        # The namespace answer language, computed once per routed request and
        # threaded through preflight and plan execution (one lookup, not two).
        # Pins bypass the router and run today's cascade unchanged, before
        # the system preflight: a pinned caller (an evaluation harness, an MCP
        # tierOverride) gets exactly the cascade's own validation, not the routed
        # path's new rejections.
        if not nested and self._caller_pinned(options):
            bad_pin = invalid_pin(options)
            if bad_pin is not None:
                raise ValidationError(f"Invalid {bad_pin}.")
            routing_metrics.record_pinned()
            return await self._run_cascade(
                request,
                trace=trace,
                on_token=on_token,
                conversation_history=conversation_history,
                deadline=deadline,
                authorization=authorization,
            )

        # System preflight (deterministic, no LLM). Only on the routed path and only
        # at the top level: a nested sub-question's text was already screened when it
        # was produced. The entrypoint's own existence check still runs first, so
        # this is defense in depth that fails open: a preflight that itself raises
        # (its own checks are fail-open, but a lookup wired in later may not be) is
        # logged and the request proceeds, as the routing design requires — downstream validation
        # (the cascade's pin range-check, the entrypoint's namespace check) still runs.
        # The namespace language and source composition are independent lookups.
        part = nested or task_step
        language, composition = await self._namespace_lookups(namespace, part=part)
        allowed = self._composition_allowed_tiers(composition)
        route_start = time.perf_counter()
        # The router (embedding, searches, classifier) starts now and runs alongside
        # the system preflight, so the preflight's lookups add no time to a request
        # it lets through. A rejected request cancels the routing before raising.
        route_task = asyncio.ensure_future(
            self._router.route(
                request.query,
                namespace,
                composition=composition,
                trace=trace,
                profile=request.profile,
                options=options,
                history=self._history_strings(conversation_history),
                nested=nested,
                task_step=task_step,
                allowed_tiers=tuple(t for t in (Tier.METRIC, Tier.STRUCTURED, Tier.KNOWLEDGE) if t in allowed),
                planned_part=planned_part,
            )
        )
        try:
            if not nested and self._system_preflight is not None:
                try:
                    verdict = await self._system_preflight.check_request(
                        request.query,
                        namespace,
                        options,
                        known_terms=self._known_terms(namespace),
                        language=language,
                    )
                except Exception:  # noqa: BLE001 — preflight fails open; the request proceeds to routing
                    logger.warning("routing_system_preflight_failed", namespace=namespace, exc_info=True)
                else:
                    if verdict.rejected:
                        raise self._rejection_error(verdict)
            outcome = await route_task
        except BaseException as exc:
            await self._cancel_speculation(route_task)
            _record_unplanned(exc, route_start, part=part, routing=True)
            raise

        # A router error (classifier failed, timed out or returned an unusable
        # verdict) runs today's cascade for this request. It still writes a
        # minimal ROUTING_SELECT record with outcome ``router-error``, so every
        # unpinned request leaves exactly one routing record.
        route_ms = (time.perf_counter() - route_start) * 1000
        router_failed = outcome.router_error or outcome.plan is None
        plan_type = None if router_failed else outcome.plan.kind.value
        try:
            if router_failed:
                self._record_routing_select(trace, outcome)
                self._log_route(outcome, outcome_label=routing_metrics.OutcomeLabel.ROUTER_ERROR, part=part)
                return await self._run_cascade(
                    request,
                    trace=trace,
                    on_token=on_token,
                    conversation_history=conversation_history,
                    deadline=deadline,
                    authorization=authorization,
                )
            return await self._execute_plan(
                outcome,
                request,
                trace,
                composition=composition,
                on_token=on_token,
                conversation_history=conversation_history,
                deadline=deadline,
                authorization=authorization,
                language=language,
                part=part,
                task_step=task_step,
            )
        except BaseException as exc:
            # A plan that raised (deadline, validation, an unhandled tier error) or was
            # cancelled (a part cut off at the deadline, a client that went away) still
            # leaves its one routing record, so failures show in RoutedRequests. The
            # router-error path was already recorded before its cascade ran, and
            # _execute_plan records its outcome only as its last step, so neither
            # path is counted twice. The handler re-raises, so behaviour is unchanged.
            if not router_failed:
                self._log_route(outcome, outcome_label=_failure_label(exc), part=part)
            raise
        finally:
            routing_metrics.record_latency(
                plan_type, route_ms=route_ms, total_ms=(time.perf_counter() - route_start) * 1000, part=part
            )

    async def _namespace_lookups(self, namespace: str, *, part: bool) -> tuple[str | None, SourceComposition]:
        """The namespace's answer language and source composition; a failure here still leaves its routing record."""
        start = time.perf_counter()
        try:
            language, composition = await asyncio.gather(
                self._namespace_language(namespace), self._composition_for(namespace)
            )
        except BaseException as exc:
            _record_unplanned(exc, start, part=part, routing=False)
            raise
        return language, composition

    async def _run_cascade(
        self,
        request: InvokeRequest,
        *,
        trace: TraceCollector | None = None,
        on_token: Callable[[str], Awaitable[None]] | None = None,
        conversation_history: list[dict[str, str]] | None = None,
        deadline: Deadline | None = None,
        authorization: str | None = None,
    ) -> InvokeResponse:
        """Resolve a query through the tier cascade and return the first hit.

        Applies source-composition gating and optional tier overrides, then tries
        Tier 1 (metrics), Tier 2 (structured query), and Tier 3 (knowledge
        synthesis) in order until one produces a result.

        Args:
            request: The inbound query request (question, namespace, options).
            trace: Optional trace collector; a new one is created when omitted.
            on_token: Optional async callback for streaming Tier-3 tokens.
            conversation_history: Optional prior turns for conversational context.
            deadline: Optional request-scoped time budget. When supplied, it is
                threaded into the Tier-2 StrategyContext so the NL→SQL correction
                shot can skip itself rather than overrun the transport ceiling. None
                preserves pre-A0 behaviour (strategies use fixed internal timeouts).
            authorization: The caller's bearer token, which graph Tier 1 sends to the
                EvaluateMetrics route; None leaves graph Tier 1 nothing to read with.

        Returns:
            The assembled InvokeResponse from the first tier that resolves.

        Raises:
            ValueError: If ``tierOverride`` is not 1, 2, or 3.
            NoResultError: If a pinned tier exhausts its fall-through with no result.
        """
        trace = trace or TraceCollector()
        query = request.query
        namespace = request.namespace
        profile = request.profile
        options = request.options

        tier_override = options.get("tierOverride")
        if tier_override is not None and tier_override not in _VALID_TIER_OVERRIDES:
            raise ValueError(f"Invalid tierOverride: {tier_override!r}. Must be 1, 2, or 3.")

        model_id_override = options.get("modelId")
        if model_id_override:
            _validate_model_id(model_id_override)
            logger.info("model_override_requested", model_id=model_id_override)

        start_tier = options.get("startTier", 1)

        # ── Source-composition gating (perf optimization) ────────────
        # Skip tiers that cannot contribute given the namespace's source composition
        # (see TierGating.from_composition). Applied only on the automatic path and
        # only on a positive zero-count signal; unknown/errors fail open.
        gating = await self._resolve_source_gating(namespace, tier_override, trace)
        if is_preview(options):
            return await self._preview(request, gating, trace, authorization, deadline)

        tier2_sparql: str | None = None
        metric_definitions: list[dict] | None = None
        # The governed definition Tier-1 matched but declined, if its
        # residual-qualifier gate fired. Threaded into Tier 2 so the authored formula
        # survives the decline instead of being discarded with the match.
        declined_metric: DeclinedMetricContext | None = None

        # ── Deep-reasoning mode owns the whole request ───────────────
        # An explicit options.mode="deep-reasoning" hands the request to the
        # reasoning loop directly instead of running the T1 -> T2 cascade first; the
        # loop has nl_to_sql and nl_to_sparql as tools. An explicit tierOverride
        # still wins.
        if tier_override is None and self._is_deep_reasoning_engaged(options):
            return await self._run_tier3(
                query,
                namespace,
                trace,
                profile=profile,
                tier2_sparql=None,
                metric_definitions=None,
                embedding=None if gating.skip_tier3_vector_search else await self._embed_query(query, None, trace),
                on_token=on_token,
                conversation_history=conversation_history,
                options=options,
                model_id=model_id_override,
                has_structured_source=gating.has_sql_backend,
                has_unstructured_source=not gating.skip_tier3_vector_search,
                deadline=deadline,
            )

        # ── Tier 1: governed segments (SQL or graph), then the Metric Resolver ──
        # The one Tier 1 entry the routed Metric plan and the previews share. Why a question governed Tier 1 shaped
        # was not answered there: the answer of a later tier says so.
        governed_refusal: dict[str, Any] | None
        result, declined_metric, metric_definitions, governed_refusal = await self._run_tier1_routes(
            request, gating, tier_override, start_tier, trace, model_id_override, authorization, deadline
        )
        if result:
            return result

        # Query embedding — shared by Tier 2 (class retrieval) and Tier 3 (vector search).
        query_embedding = await self._embed_query(query, tier_override, trace)

        strategy = self._resolve_strategy_selection(options, tier_override)
        if await self._should_run_tier2(
            strategy, gating, tier_override, options, query, namespace, query_embedding, trace
        ):
            strategy_result, tier2_sparql = await self._run_tier2(
                query,
                namespace,
                profile,
                options,
                trace,
                embedding=query_embedding,
                strategy_selection=strategy,
                tier_override=tier_override,
                model_id=model_id_override,
                deadline=deadline,
                declined_metric=declined_metric,
                has_unstructured_source=not gating.skip_tier3_vector_search,
                structured_backends=gating.structured_backends,
                surface_drop=True,
            )
            if strategy_result:
                return _with_governed_refusal(strategy_result, governed_refusal)

        if self._should_run_tier3(tier_override):
            # For a structured-only namespace there is no chunk_ index, so pass
            # embedding=None: Tier 3's vector-search sub-step self-skips (via the
            # `embedding is not None` gate in KnowledgeRetriever.resolve) while graph
            # traversal + synthesis still run. tier2_sparql grounding used the real one.
            tier3 = await self._run_tier3(
                query,
                namespace,
                trace,
                profile=profile,
                tier2_sparql=tier2_sparql,
                metric_definitions=metric_definitions,
                embedding=None if gating.skip_tier3_vector_search else query_embedding,
                on_token=on_token,
                conversation_history=conversation_history,
                options=options,
                model_id=model_id_override,
                # Seed URIs need the query embedding regardless of the vector-search
                # skip gate above, so pass it explicitly (not the possibly-None
                # `embedding` param). None only when Tier-1-pinned (no embed ran).
                seed_embedding=query_embedding,
                # gating.has_sql_backend is the structured-source signal and
                # skip_tier3_vector_search the no-unstructured-source one. The agentic
                # path uses both to withhold inapplicable tools from the planner:
                # structured tools on a document-only namespace, and the chunk/topic
                # retrievers on a structured-only one.
                has_structured_source=gating.has_sql_backend,
                has_unstructured_source=not gating.skip_tier3_vector_search,
                deadline=deadline,
            )
            return _with_governed_refusal(tier3, governed_refusal)

        if governed_refusal is not None:
            # A pinned Tier 1 whose governed call the engine refused: say why there is no result.
            raise NoResultError(
                f"No result for the requested tier (tierOverride={tier_override}): a governed definition matched"
                f" but could not be evaluated ({governed_refusal['code']})",
                tier=tier_override if isinstance(tier_override, int) else None,
            )

        # A pinned tier that yields nothing is "no data found" (NoResultError, 404),
        # not a server fault.
        raise NoResultError(
            f"No result for the requested tier (tierOverride={tier_override})",
            tier=tier_override if isinstance(tier_override, int) else None,
        )

    # ── Routed execution (intelligent router) ────────────────────────────────
    # These methods run only when a router is configured and the request is not
    # pinned. They reuse the cascade's tier runners (``_run_tier1/2/3``) so every
    # executed tier keeps its own authorization and SQL firewall; the router only
    # chose which plan to run.

    def _caller_pinned(self, options: dict) -> bool:
        """Whether the caller pinned a path, so the router is bypassed.

        ``tierOverride`` runs one tier, ``startTier`` runs the cascade from that
        tier, and ``mode = deep-reasoning`` runs deep reasoning. ``strategy`` only
        picks the Tier-2 engine and is NOT a pin: a routed request may still select
        it when Tier 2 runs.
        """
        if options.get("tierOverride") is not None:
            return True
        start_tier = options.get("startTier", 1)
        if isinstance(start_tier, int) and not isinstance(start_tier, bool) and start_tier != 1:
            return True
        # Only the request's own mode is a pin. A deep-reasoning deployment default
        # is left to the tier runners (``force_standard`` keeps routed tiers standard
        # under it), so the router still runs for a request that sends no mode.
        if options.get("mode") is None:
            return False
        resolved, _ = resolve_mode(
            options.get("mode"),
            deployment_default=Mode.STANDARD,
            deep_reasoning_available=self._agentic_retriever is not None,
        )
        return resolved is Mode.DEEP_REASONING

    def _rejection_error(self, verdict: object) -> ServeError:
        """Map a system-preflight rejection to the client error the caller sees.

        ``GIBBERISH`` is the only well-formed-but-rejected case that is a wire
        ``RejectionCode``; an unknown namespace is a 404; an empty query or an
        invalid pin is a ``ValidationError`` (never sent as a wire rejection code).
        """
        code = getattr(verdict, "code", None)
        message = getattr(verdict, "message", "")
        if code is RejectionCode.GIBBERISH:
            return QueryRejectedError(message, rejection_code=RejectionCode.GIBBERISH.value)
        if code is RejectionCode.UNKNOWN_NAMESPACE:
            return NamespaceNotFoundError(message)
        return ValidationError(message)

    async def _namespace_language(self, namespace: str) -> str | None:
        """The namespace's answer language tag, or ``None`` (fail-open)."""
        if self._sources_registry is None:
            return None
        try:
            return await self._sources_registry.namespace_language(namespace)
        except Exception as exc:  # noqa: BLE001 — a language-lookup failure must not block routing
            logger.warning("routing_language_lookup_failed", namespace=namespace, error_type=type(exc).__name__)
            return None

    def _known_terms(self, namespace: str) -> list[str]:
        """The namespace's governed-metric names, so a metric question is never rejected as gibberish.

        ``list_all``'s compact summary carries each metric's name and display name
        but no synonyms, so a synonym-only question is not covered here; the
        gibberish check never rejects a question of three tokens or fewer anyway,
        and the real matcher (behind the router) adds synonyms.
        """
        try:
            summaries = self._metric_resolver.list_all(namespace)
        except Exception as exc:  # noqa: BLE001 — no known terms just means an ungrounded gibberish check
            logger.warning("routing_known_terms_failed", namespace=namespace, error_type=type(exc).__name__)
            return []
        terms: list[str] = []
        for summary in summaries or []:
            for key in ("name", "display_name"):
                value = summary.get(key)
                if isinstance(value, str) and value.strip():
                    terms.append(value)
        return terms

    @staticmethod
    def _history_strings(conversation_history: list[dict[str, str]] | None) -> list[str]:
        """Flatten prior turns into one grounding string each (datamarked by the classifier)."""
        if not conversation_history:
            return []
        out: list[str] = []
        for turn in conversation_history:
            if not isinstance(turn, dict):
                continue
            text = " ".join(str(v) for v in turn.values() if isinstance(v, str) and v.strip())
            if text:
                out.append(text)
        return out

    async def _composition_for(self, namespace: str) -> SourceComposition:
        """The namespace's source composition, fail-open to ``unknown`` (run everything)."""
        if self._sources_registry is None:
            return SourceComposition.unknown_composition()
        try:
            composition = await self._sources_registry.get_source_composition(namespace)
        except Exception as exc:  # noqa: BLE001 — an uncertain read fails open
            logger.warning("routing_composition_lookup_failed", namespace=namespace, error_type=type(exc).__name__)
            return SourceComposition.unknown_composition()
        return composition

    def _composition_allowed_tiers(self, composition: SourceComposition) -> set[Tier]:
        """The tiers the namespace can serve, from the canonical composition rule.

        Reuses ``TierGating.from_composition`` (the orchestrator's one rule) rather
        than adding another copy: Tier 1 needs a SQL backend (a graph-only
        namespace has no SQL for it), Tier 2 any structured backend, Tier 3 always.
        """
        gating = TierGating.from_composition(composition, graph_tier1=self._tier1_reads_graph_sources)
        allowed: set[Tier] = set()
        if not gating.skip_tier1:
            allowed.add(Tier.METRIC)
        if not gating.skip_tier2:
            allowed.add(Tier.STRUCTURED)
        allowed.add(Tier.KNOWLEDGE)
        return allowed

    async def _execute_plan(
        self,
        outcome: RouteOutcome,
        request: InvokeRequest,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        deadline: Deadline | None,
        authorization: str | None = None,
        language: str | None,
        part: bool = False,
        task_step: bool = False,
    ) -> InvokeResponse:
        """Execute the routed plan and return the assembled response.

        ``part`` is True for a compound part or task step: its single-tier handler
        does not escalate to deep reasoning. ``task_step`` is True for a task step
        only: its structured plan keeps the single-shot SQL writer (see
        ``_execute_single_tier``).
        """
        plan = outcome.plan
        assert plan is not None  # guarded by the caller (router_error / plan is None)
        query = outcome.query
        namespace = request.namespace
        # One ROUTING_SELECT trace step per routed request (the routing-time
        # fields; the execution outcome goes to the log record below, as the trace
        # snapshot is taken by the tier assembler before the outcome is known).
        self._record_routing_select(trace, outcome)

        rewritten = _retry_as_asked(outcome, request.query)
        if not part and (
            rewritten or (outcome.interpretation is None and self._graph_tier1_skipped_by(plan, composition))
        ):
            as_asked = await self._tier1_as_asked(
                request, trace, request.options.get("modelId") or None, authorization, deadline, rewritten=rewritten
            )
            if as_asked is not None:
                response, outcome_label = as_asked
                self._stamp_execution_mode(response)
                self._stamp_metadata(response, request, request.options.get("modelId") or None)
                self._log_route(outcome, outcome_label=outcome_label, part=part)
                return response

        if plan.kind is PlanKind.CLARIFY:
            response = self._clarify_response(plan, trace, namespace)
            self._stamp_execution_mode(response)
            self._stamp_metadata(response, request, with_model=False)
            self._log_route(outcome, outcome_label=routing_metrics.OutcomeLabel.CLARIFY, part=part)
            return response
        if plan.kind is PlanKind.NO_SOURCE:
            response = self._no_source_response(trace, language)
            self._stamp_execution_mode(response)
            self._stamp_metadata(response, request, with_model=False)
            self._log_route(outcome, outcome_label=routing_metrics.OutcomeLabel.NO_SOURCE, part=part)
            return response

        model_id = request.options.get("modelId") or None
        # Reuse the embedding the router already computed (LLD Decision 8), for every
        # plan: a metric plan can still run Tier 2, deep reasoning or a fallback Tier 3,
        # and Tier 1 ignores it. It is the embedding of the question that runs (the
        # router re-embeds a rewritten question). ``None`` (the embedding call failed
        # during routing) is handled by each tier as a degraded search, as in the cascade.
        embedding = outcome.embedding

        task_id: str | None = None
        if plan.kind is PlanKind.SINGLE_TIER:
            response, outcome_label = await self._execute_single_tier(
                plan,
                request,
                query,
                trace,
                composition=composition,
                embedding=embedding,
                model_id=model_id,
                on_token=on_token,
                conversation_history=conversation_history,
                deadline=deadline,
                documents_relevant=outcome.documents.relevant_docs,
                authorization=authorization,
                part=part,
                task_step=task_step,
                exhaustive=bool(outcome.intent and outcome.intent.flags.exhaustive),
            )
        elif plan.kind is PlanKind.COMPOUND:
            task_id = new_task_id()
            response, outcome_label = await self._run_compound(
                plan,
                request,
                trace,
                composition=composition,
                language=language,
                deadline=deadline,
            )
        elif plan.kind is PlanKind.TASK:
            response, outcome_label, task_id = await self._run_task_plan(
                outcome,
                request,
                query,
                trace,
                composition=composition,
                language=language,
                on_token=on_token,
                conversation_history=conversation_history,
                deadline=deadline,
            )
        elif plan.kind is PlanKind.HYBRID and (
            hybrid := await self._run_hybrid(
                query, request, trace, composition=composition, model_id=model_id, deadline=deadline, language=language
            )
        ):
            response, outcome_label = hybrid, routing_metrics.OutcomeLabel.HYBRID
        else:
            # AGENTIC runs deep reasoning. A HYBRID plan whose candidate step gave
            # nothing (no split, no rows, no report link, no seams) does too.
            response = await self._run_agentic(
                query,
                namespace,
                trace,
                profile=request.profile,
                embedding=embedding,
                on_token=on_token,
                conversation_history=conversation_history,
                options=request.options,
                model_id=model_id,
                composition=composition,
                exhaustive=self._routed_exhaustive_deep and bool(outcome.intent and outcome.intent.flags.exhaustive),
            )
            outcome_label = (
                routing_metrics.OutcomeLabel.AGENTIC
                if plan.kind is PlanKind.AGENTIC
                else routing_metrics.OutcomeLabel.HYBRID
            )

        self._stamp_execution_mode(response)
        self._stamp_metadata(response, request, model_id)
        self._apply_interpretation(response, outcome, language)
        self._log_route(outcome, outcome_label=outcome_label, task_id=task_id, part=part)
        return response

    async def _run_hybrid(
        self,
        query: str,
        request: InvokeRequest,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        model_id: str | None,
        deadline: Deadline | None,
        language: str | None,
    ) -> InvokeResponse | None:
        """Answer a HYBRID plan from every SQL candidate's report; ``None`` falls back to deep reasoning.

        The question is split (one guarded call) into a column-only SQL question and
        the report condition. The SQL question runs through Tier 2 (the single-shot
        writer, then the deep-reasoning SQL agent when it finds no rows) with the request's
        own principal, so the firewall, Cedar and grants apply as for any structured
        question. Each returned record's report is read by its id, screened, and
        checked by one bounded probe; the answer is computed in code over the
        confirmed records and screened by the serve output guardrail. An
        ``AccessDeniedError`` from Tier 2 propagates; any other failure of the
        candidate step returns ``None``.
        """
        deps = self._hybrid_plan
        if deps is None:
            return None
        start = time.perf_counter()
        budget = self._ensure_deadline(deadline)
        # The split and the candidate query may use only what the deep-reasoning
        # fallback does not need: a filter that finds nothing then still leaves time
        # to fall back, instead of running the request into serve's own timeout. The
        # report checks that follow use the whole request budget, since a candidate
        # set always gives an answer (a lower bound when some reports go unchecked).
        candidate_budget = Deadline(budget_s=max(0.0, budget.remaining_s() - self._hybrid_fallback_reserve_s))
        if candidate_budget.remaining_s() < _HYBRID_MIN_CANDIDATE_S:
            trace.record("hybrid.verify", "skipped", 0, detail={"reason": "no_time"})
            return None
        split = await deps.splitter.split(query, deadline=candidate_budget)
        if split is None:
            trace.record("hybrid.verify", "skipped", 0, detail={"reason": "no_split"})
            return None

        sql_failed = False

        async def tier2_rows(sql_question: str, strategy: StrategyOption) -> list[dict] | None:
            nonlocal sql_failed
            try:
                response, _ = await self._run_tier2(
                    sql_question,
                    request.namespace,
                    request.profile,
                    request.options,
                    trace,
                    strategy_selection=strategy,
                    tier_override=None,
                    model_id=model_id,
                    deadline=candidate_budget,
                    has_unstructured_source=composition.has_unstructured_source,
                    structured_backends=composition.structured_backends,
                )
            except AccessDeniedError:
                raise
            except Exception as exc:  # noqa: BLE001 — a failed candidate query falls back to deep reasoning
                logger.warning("hybrid_candidate_query_failed", error_type=type(exc).__name__)
                sql_failed = True
                return None
            if response is None or response.result is None:
                # Tier 2 caught a strategy failure (or had no acceptable result):
                # unlike a query that ran and returned no rows, this is a SQL failure.
                sql_failed = True
                return None
            return list(response.result.result_rows or [])

        async def run_sql(sql_question: str) -> list[dict] | None:
            # A pinned strategy is used as is. Otherwise the single-shot writer runs
            # first (seconds); when it finds no rows (only an empty result: a candidate
            # list is never a single aggregate row), the deep-reasoning SQL agent
            # tries once: a candidate filter often names a coded column value (a
            # category, a severity) that the writer guesses and the agent looks up.
            nonlocal sql_failed
            try:
                async with asyncio.timeout(candidate_budget.remaining_s()):
                    pinned = self._explicit_strategy(request.options)
                    if pinned is not None:
                        return await tier2_rows(sql_question, pinned)
                    default = self._resolve_strategy_selection(request.options, None) or DEFAULT_STRATEGY
                    rows = await tier2_rows(sql_question, default)
                    if rows or candidate_budget.remaining_s() < _HYBRID_MIN_CANDIDATE_S:
                        return rows
                    logger.info("hybrid_candidate_query_retry_agent")
                    return await tier2_rows(sql_question, StrategyOption.DEEP_REASONING)
            except TimeoutError:
                logger.info("hybrid_candidate_query_timed_out")
                sql_failed = True
                return None

        reader = IndexedReportReader(
            deps.retriever, request.namespace, read_tool=deps.read_tool, key_of=deps.key_of, screener=deps.screener
        )
        probe = ReportConditionProbe(
            llm=deps.probe_llm,
            reader=reader,
            condition=split.condition,
            model_id=deps.probe_model_id,
            guardrail_id=deps.live_guardrail_id(),
        )
        source = SqlCandidateSource(split, run_sql, reader)
        answer = await HybridEngine(source, probe).run(query, deadline=budget)
        duration_ms = int((time.perf_counter() - start) * 1000)
        if answer is None:
            reason = source.fallback_reason or "no_candidates"
            if reason == "no_rows" and sql_failed:
                reason = "sql_no_result"
            trace.record("hybrid.verify", "skipped", duration_ms, detail={"reason": reason})
            return None
        trace.record(
            "hybrid.verify",
            "success",
            duration_ms,
            detail={
                "aggregation": answer.aggregation.value,
                "candidates": answer.total_candidates,
                "matched": answer.match_count,
                "lowerBound": answer.lower_bound,
            },
        )
        text, blocked = await self._screen_output(answer.answer)
        return self._composite_response(
            answer=text,
            blocked=blocked,
            trace=trace,
            language=language,
            citations=(),
            documents=(),
            sql_sources=(),
            structured_rows=(),
            sub_answers=(),
            degraded_sources=(),
            partial=answer.lower_bound,
            outcome_code=None,
            task_plan=None,
            rationale=(
                f"Hybrid plan: {answer.match_count} of {answer.total_candidates} candidate records "
                "confirmed in their reports"
            ),
        )

    async def _execute_single_tier(
        self,
        plan: ExecutionPlan,
        request: InvokeRequest,
        query: str,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        embedding: list[float] | None,
        model_id: str | None,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        deadline: Deadline | None,
        documents_relevant: bool,
        authorization: str | None = None,
        part: bool = False,
        task_step: bool = False,
        exhaustive: bool = False,
    ) -> tuple[InvokeResponse, str]:
        """Run the one chosen tier, with the empty-answer and execution-error fallbacks.

        ``AccessDeniedError`` (and its subclasses) and client errors always
        propagate; a server-side failure (a tier that RAISES) falls back to the
        remaining runnable tiers or deep reasoning. An empty or declined
        answer is NOT a raise — each tier handler decides confident-empty vs
        escalation itself.
        """
        tier = plan.tiers[0]
        attempts = _TierAttempts(part=part)
        try:
            if tier is Tier.METRIC:
                return await self._single_tier_metric(
                    request,
                    query,
                    trace,
                    composition=composition,
                    embedding=embedding,
                    model_id=model_id,
                    on_token=on_token,
                    conversation_history=conversation_history,
                    deadline=deadline,
                    authorization=authorization,
                    attempts=attempts,
                )
            if tier is Tier.STRUCTURED:
                return await self._single_tier_structured(
                    request,
                    query,
                    trace,
                    composition=composition,
                    embedding=embedding,
                    model_id=model_id,
                    on_token=on_token,
                    conversation_history=conversation_history,
                    deadline=deadline,
                    declined_metric=None,
                    attempts=attempts,
                    # A router-chosen structured plan runs the deep-reasoning SQL
                    # agent when the caller did not pin a strategy (see
                    # _single_tier_structured). The metric-decline fall-through keeps
                    # the default chain, so it is not set there. The agent writes SQL
                    # only, so a namespace with a graph source keeps the default chain,
                    # which also tries NL-to-SPARQL. A task step keeps the single-shot
                    # writer too: its steps run one after another inside the task's
                    # budget (TASK_TIME_BUDGET_S), and one agent run (about 35 s on
                    # BIRD) leaves the next step no time. A step is one lookup by
                    # construction, which the single-shot writer answers.
                    deep_reasoning_default=not task_step
                    and StructuredBackend.RDF_SPARQL not in (composition.structured_backends or frozenset()),
                )
            return await self._single_tier_knowledge(
                request,
                query,
                trace,
                composition=composition,
                embedding=embedding,
                model_id=model_id,
                on_token=on_token,
                conversation_history=conversation_history,
                attempts=attempts,
                exhaustive=exhaustive,
            )
        except AccessDeniedError:
            # Authorization denials (incl. NamespaceScopeDeniedError) always propagate.
            raise
        except ServeError as exc:
            # A client error (4xx, incl. NoResultError 404) is terminal; only a
            # server-side failure (5xx, e.g. DataSourceUnavailableError) falls back.
            if exc.status_code < 500:
                raise
            return await self._execution_error_fallback(
                tier,
                request,
                query,
                trace,
                composition=composition,
                embedding=embedding,
                model_id=model_id,
                on_token=on_token,
                conversation_history=conversation_history,
                deadline=deadline,
                documents_relevant=documents_relevant,
                error=exc,
                authorization=authorization,
                attempts=attempts,
            )
        except Exception as exc:  # noqa: BLE001 — an execution error falls back, never crashes the request
            return await self._execution_error_fallback(
                tier,
                request,
                query,
                trace,
                composition=composition,
                embedding=embedding,
                model_id=model_id,
                on_token=on_token,
                conversation_history=conversation_history,
                deadline=deadline,
                documents_relevant=documents_relevant,
                error=exc,
                authorization=authorization,
                attempts=attempts,
            )

    def _graph_tier1_skipped_by(self, plan: ExecutionPlan, composition: SourceComposition) -> bool:
        """Whether a structured lookup plan leaves out the graph Tier 1 that runs first on a graph namespace.

        The classifier is grounded only on governed metric names, so a question over a graph whose
        Tier 1 is segments only is planned for Tier 2 and graph Tier 1 never reads it. Only a
        single-tier structured plan is preempted: a knowledge or deep-reasoning plan is never
        replaced by one graph count.
        """
        backends = composition.structured_backends or frozenset()
        return (
            plan.kind is PlanKind.SINGLE_TIER
            and plan.tiers == (Tier.STRUCTURED,)
            and self._graph_tier1 is not None
            and StructuredBackend.RDF_SPARQL in backends
        )

    async def _tier1_as_asked(
        self,
        request: InvokeRequest,
        trace: TraceCollector,
        model_id: str | None,
        authorization: str | None,
        deadline: Deadline | None,
        *,
        rewritten: bool,
    ) -> tuple[InvokeResponse, str] | None:
        """Tier 1's answer to the question as the user wrote it, or None when Tier 1 declines it.

        Two callers. ``rewritten``: a complete question stands alone, so a rewrite the classifier made from earlier
        turns ("How many customers in Denver?" read as "How many big spenders in Seattle?") must not replace it; a
        follow-up that needs the earlier turn ("In Denver?", "Big spenders?") is declined here and runs as rewritten.
        Otherwise the plan left out the graph Tier 1 of a graph namespace, which runs first on the unrewritten
        question, the graph route included.
        """
        started = time.perf_counter()
        gating = await self._resolve_source_gating(request.namespace, None, trace, record=False)
        with answering_as_asked() if rewritten else contextlib.nullcontext():
            result, _, _, _ = await self._run_tier1_routes(
                request, gating, None, 1, trace, model_id, authorization, deadline
            )
        if result is None:
            # The Tier 1 steps above read the question as typed; the ones after this read the plan's question.
            elapsed = int((time.perf_counter() - started) * 1000)
            reason = "rewrite" if rewritten else "graph_first"
            trace.record(
                StepId.T1_METRIC_MATCH, "as_asked_declined", elapsed, detail={"asAsked": True, "reason": reason}
            )
            logger.info("tier1_as_asked_declined", namespace=request.namespace, reason=reason)
            return None
        return result, _tier1_outcome_label(result)

    async def _single_tier_metric(
        self,
        request: InvokeRequest,
        query: str,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        embedding: list[float] | None,
        model_id: str | None,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        deadline: Deadline | None,
        authorization: str | None = None,
        attempts: _TierAttempts | None = None,
    ) -> tuple[InvokeResponse, str]:
        """Tier 1: a hit (empty rows included) is returned; a decline goes to Tier 2.

        Runs the full base Tier-1 path (``_run_tier1_routes``): graph Tier 1 first on
        an RDF namespace, then the fragment (composed-metric) path and the legacy
        metric match, with the caller's ``authorization`` threaded to graph Tier 1 —
        so a routed metric plan reaches exactly the Tier 1 the cascade would.
        """
        attempts = attempts if attempts is not None else _TierAttempts()
        attempts.tiers.append(Tier.METRIC)
        gating = await self._resolve_source_gating(request.namespace, None, trace, record=False)
        # Run Tier 1 on the query that actually runs. A clarification reply or an
        # opt-out rewrites the question (the router sets ``outcome.query``), but the
        # Tier-1 routes match on the request's own ``query``, so without this the
        # governed metric is matched on the original ambiguous text and returns the
        # unfiltered total while the answer claims to be the rewritten one.
        tier1_request = request if query == request.query else request.model_copy(update={"query": query})
        result, declined, _, refusal = await self._run_tier1_routes(
            tier1_request, gating, None, 1, trace, model_id, authorization, deadline
        )
        if result is not None:
            # A real empty Tier-1 answer is confident-empty, returned as is.
            return result, _tier1_outcome_label(result)
        if declined is not None:
            # The sliced-metric route: Tier 2 extends the governed definition.
            attempts.withheld_metrics = _qualified_metric_ids(declined)
            response, label = await self._single_tier_structured(
                request,
                query,
                trace,
                composition=composition,
                embedding=embedding,
                model_id=model_id,
                on_token=on_token,
                conversation_history=conversation_history,
                deadline=deadline,
                declined_metric=declined,
                attempts=attempts,
            )
            return _with_governed_refusal(response, refusal), label
        # Tier 1 matched no governed metric, so the route was wrong rather than the
        # answer empty: Tier 2 answers the question, as the cascade would (and as the
        # Tier 1 trace step already says). With no database source there is nothing
        # else to run, and the empty answer stands.
        if composition.has_structured_source:
            response, label = await self._single_tier_structured(
                request,
                query,
                trace,
                composition=composition,
                embedding=embedding,
                model_id=model_id,
                on_token=on_token,
                conversation_history=conversation_history,
                deadline=deadline,
                declined_metric=None,
                attempts=attempts,
            )
            return _with_governed_refusal(response, refusal), label
        empty = _with_governed_refusal(self._empty_result_response(trace, tier=1), refusal)
        return empty, routing_metrics.OutcomeLabel.CONFIDENT_EMPTY

    async def _single_tier_structured(
        self,
        request: InvokeRequest,
        query: str,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        embedding: list[float] | None,
        model_id: str | None,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        deadline: Deadline | None,
        declined_metric: DeclinedMetricContext | None,
        attempts: _TierAttempts | None = None,
        deep_reasoning_default: bool = False,
    ) -> tuple[InvokeResponse, str]:
        """Tier 2: a trusted answer is returned; nothing it trusts escalates to deep reasoning.

        ``_run_tier2`` already applies the empty-answer rule: it keeps a confident-empty
        answer (a RANGE refusal, a FIELD refusal in a database-only namespace, or an
        empty result at confidence >= 0.3) and returns ``None`` for the escalation
        cases (no rows below confidence 0.3, or a FIELD refusal with documents), so
        a ``None`` here is the empty-answer fallback.

        ``deep_reasoning_default`` is True only for a router-chosen structured plan
        (``Tier.STRUCTURED`` single-tier): with no caller-pinned strategy it selects
        the Tier-2 deep-reasoning SQL agent, whose iterative schema discovery and
        self-correction answer a structured question the single-shot chain gets
        wrong far more often than it adds (measured +8/40 on COA-100 BIRD). A
        caller-supplied ``options.strategy`` pin is always honoured over this
        default. The metric-decline fall-through leaves it False so the governed
        formula still reaches the single-shot writer (the agent does not forward it).
        """
        attempts = attempts if attempts is not None else _TierAttempts()
        attempts.tiers.append(Tier.STRUCTURED)
        pinned = self._explicit_strategy(request.options)
        writer_first = pinned is None and deep_reasoning_default and self._routed_sql_mode == "writer_first"
        if pinned is not None:
            strategy = pinned
        elif deep_reasoning_default and not writer_first:
            strategy = StrategyOption.DEEP_REASONING
        else:
            strategy = self._resolve_strategy_selection(request.options, None) or DEFAULT_STRATEGY

        async def run(selection: StrategyOption) -> tuple[InvokeResponse | None, str | None]:
            return await self._run_tier2(
                query,
                request.namespace,
                request.profile,
                request.options,
                trace,
                embedding=embedding,
                strategy_selection=selection,
                tier_override=None,
                model_id=model_id,
                deadline=deadline,
                declined_metric=declined_metric,
                has_unstructured_source=composition.has_unstructured_source,
                structured_backends=composition.structured_backends,
                surface_drop=True,
            )

        response, sparql = await run(strategy)
        if writer_first and not self._is_tier2_refusal(response) and self._writer_answer_is_weak(response):
            # The writer's answer is empty or unsure: the agent, which looks up
            # column values and corrects itself, gets one attempt. A refusal (a period
            # or measure the tables do not hold) is final and never retried. The agent's
            # answer replaces the writer's only when it has rows or the writer had none;
            # an agent failure other than a denial keeps the writer's answer.
            logger.info("routed_sql_retry_agent", had_answer=response is not None)
            try:
                agent_response, agent_sparql = await run(StrategyOption.DEEP_REASONING)
            except AccessDeniedError:
                raise
            except Exception:  # noqa: BLE001 — the writer's answer stands
                logger.warning("routed_sql_agent_failed", exc_info=True)
                agent_response, agent_sparql = None, None
            writer_rows = bool(response is not None and response.result and response.result.result_rows)
            agent_rows = bool(
                agent_response is not None and agent_response.result and agent_response.result.result_rows
            )
            if agent_response is not None and (agent_rows or not writer_rows):
                response, sparql = agent_response, agent_sparql
        if response is not None:
            label = (
                routing_metrics.OutcomeLabel.CONFIDENT_EMPTY
                if not (response.result.result_rows or [])
                else routing_metrics.OutcomeLabel.STRUCTURED
            )
            return response, label
        if attempts.part:
            # A compound part or task step does not escalate (it would outlast the
            # shared budget): its empty answer stands, and the join notes it.
            return self._empty_result_response(trace, tier=2), routing_metrics.OutcomeLabel.CONFIDENT_EMPTY
        attempts.deep = True
        agentic = await self._run_agentic(
            query,
            request.namespace,
            trace,
            profile=request.profile,
            embedding=embedding,
            on_token=on_token,
            conversation_history=conversation_history,
            options=request.options,
            model_id=model_id,
            composition=composition,
            tier2_sparql=sparql,
            withheld_metrics=_qualified_metric_ids(declined_metric),
        )
        return agentic, routing_metrics.OutcomeLabel.EMPTY_ANSWER_FALLBACK

    @staticmethod
    def _is_tier2_refusal(response: InvokeResponse | None) -> bool:
        """Whether ``response`` is Tier 2's final refusal (a RANGE or database-only FIELD refusal)."""
        if response is None or response.result is None:
            return False
        return bool((response.result.metadata or {}).get("tier2Refusal"))

    def _writer_answer_is_weak(self, response: InvokeResponse | None) -> bool:
        """Whether a single-shot Tier 2 answer should get the SQL agent's attempt.

        Weak means no answer, no rows, low confidence, or one row whose every value is
        zero or NULL: a count, sum or percentage of 0 is most often a filter on a value
        the writer guessed (a label spelled differently in the data), and it comes
        back as a confident row. A genuine 0 costs one agent run, which returns it too.
        """
        if response is None or response.result is None:
            return True
        rows = response.result.result_rows or []
        if not rows:
            return True
        if len(rows) == 1 and _all_zero_or_null(rows[0]):
            return True
        confidence = response.result.confidence.score if response.result.confidence is not None else 0.0
        return confidence < self._routed_sql_agent_below

    async def _single_tier_knowledge(
        self,
        request: InvokeRequest,
        query: str,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        embedding: list[float] | None,
        model_id: str | None,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        attempts: _TierAttempts | None = None,
        exhaustive: bool = False,
    ) -> tuple[InvokeResponse, str]:
        """Tier 3 standard: no relevant passage escalates to deep reasoning.

        ``exhaustive`` (a "list every X" question) widens the standard attempt's
        passage search and gives its synthesis one passage per document.

        When deep reasoning could replace the standard attempt, its tokens are held
        back until it is kept: if it is replaced (or raises and a fallback answers),
        its text never reaches the client, so the stream carries one answer, not a
        refusal followed by the real answer. When nothing can replace it (a compound
        part or task step, which never escalates, or a deployment without deep
        reasoning), its tokens stream as they are written.
        """
        attempts = attempts if attempts is not None else _TierAttempts()
        attempts.tiers.append(Tier.KNOWLEDGE)
        held: list[str] = []
        can_escalate = not attempts.part and self._agentic_retriever is not None

        async def hold(token: str) -> None:
            held.append(token)

        if on_token is None:
            standard_on_token = None
        elif can_escalate:
            standard_on_token = hold
        else:
            standard_on_token = on_token

        # Deep reasoning runs alongside, into its own trace and held tokens, so
        # nothing of it reaches the client unless it becomes the answer.
        deep_task: asyncio.Task[InvokeResponse] | None = None
        deep_tracker: LlmUsageTracker | None = None
        request_tracker: LlmUsageTracker | None = None
        deep_trace = TraceCollector()
        deep_held: list[str] = []
        if self._speculative_deep_reasoning and can_escalate:

            async def hold_deep(token: str) -> None:
                deep_held.append(token)

            # The speculative run has its own usage tracker, merged into the request's
            # only when its answer is kept: an abandoned run's Bedrock calls keep going
            # after cancellation and must not leave the request's accounting pending.
            # Its calls also run on the speculative executor (see ``mark_speculative``).
            request_tracker = current_tracker()
            deep_tracker = LlmUsageTracker() if request_tracker is not None else None

            async def speculative() -> InvokeResponse:
                from .clients.bedrock import mark_speculative

                mark_speculative()
                return await self._run_agentic(
                    query,
                    request.namespace,
                    deep_trace,
                    profile=request.profile,
                    embedding=embedding,
                    on_token=hold_deep if on_token is not None else None,
                    conversation_history=conversation_history,
                    options=request.options,
                    model_id=model_id,
                    composition=composition,
                )

            deep_task = start_tracked_task(speculative(), deep_tracker)
        standard_steps_start = len(trace.steps)
        try:
            response = await self._routed_tier3(
                query,
                request.namespace,
                trace,
                profile=request.profile,
                options=request.options,
                composition=composition,
                embedding=embedding,
                on_token=standard_on_token,
                conversation_history=conversation_history,
                model_id=model_id,
                deep=False,
                exhaustive=exhaustive,
            )
        except BaseException:
            await self._cancel_speculation(deep_task)
            raise
        # Fallback: escalate to one deep-reasoning attempt when standard Tier 3
        # found no relevant passage, synthesized a "could not answer from the context"
        # refusal, OR answered but marked the retrieved passages insufficient to settle
        # the question (a hedge — it had relevant passages but not the fact asked for; an
        # out-of-domain question instead retrieves loosely related passages and answers
        # nothing). The relevance score separates none of these; the synthesizer's markers
        # do. A partial answer that IS correct carries no marker, so it is NOT escalated.
        # Deep reasoning is the better answer when it can answer; when it also cannot, its
        # result is already an honest low-confidence refusal/hedge (the synthesizer caps
        # it), so returning it yields a plain "cannot answer/confirm from these documents".
        escalate = (
            self._tier3_found_nothing(response.result)
            or self._tier3_could_not_answer(response.result)
            or self._tier3_insufficient_context(response.result)
        )
        if escalate and can_escalate:
            # Deep reasoning replaces the standard answer, so the standard run's
            # answer-faithfulness verdict judged an answer the caller never gets.
            _drop_replaced_answer_faithfulness(trace.steps[standard_steps_start:])
        if escalate and can_escalate and deep_task is not None:
            attempts.deep = True
            agentic = await deep_task
            if deep_tracker is not None and request_tracker is not None:
                request_tracker.absorb(deep_tracker.snapshot())
            trace.absorb(deep_trace)
            # The speculative run built its response from its own collector; the answer
            # carries the request's trace, which holds the routing record and both runs.
            if agentic.result is not None:
                agentic.result.trace = trace.steps
            if on_token is not None:
                for token in deep_held:
                    await on_token(token)
            return agentic, routing_metrics.OutcomeLabel.EMPTY_ANSWER_FALLBACK
        await self._cancel_speculation(deep_task)
        # Only when deep reasoning exists: without it, the "escalation" would run the
        # same standard answer again after this one already streamed.
        if escalate and can_escalate:
            attempts.deep = True
            agentic = await self._run_agentic(
                query,
                request.namespace,
                trace,
                profile=request.profile,
                embedding=embedding,
                on_token=on_token,
                conversation_history=conversation_history,
                options=request.options,
                model_id=model_id,
                composition=composition,
            )
            return agentic, routing_metrics.OutcomeLabel.EMPTY_ANSWER_FALLBACK
        if on_token is not None:
            for token in held:
                await on_token(token)
        return response, routing_metrics.OutcomeLabel.KNOWLEDGE

    @staticmethod
    async def _cancel_speculation(task: asyncio.Task | None) -> None:
        """Cancel a speculative deep-reasoning run that is not needed, and wait for it to stop."""
        if task is None or task.done():
            if task is not None and task.done() and not task.cancelled():
                task.exception()  # retrieved, so an unused failure is not reported as unhandled
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _run_agentic(
        self,
        query: str,
        namespace: str,
        trace: TraceCollector,
        *,
        profile: dict,
        embedding: list[float] | None,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        options: dict,
        model_id: str | None,
        composition: SourceComposition,
        tier2_sparql: str | None = None,
        exhaustive: bool = False,
        withheld_metrics: frozenset[str] = frozenset(),
    ) -> InvokeResponse:
        """Run deep reasoning for the routed path (AGENTIC and the empty-answer fallback).

        Forces the loop regardless of ``options.mode``; a namespace with no
        agentic retriever degrades to standard Tier 3 (``_run_tier3`` handles both).
        ``exhaustive`` is the router's enumeration flag, carried to the agentic
        retriever's final synthesis; the fallback callers leave it False.
        """
        return await self._routed_tier3(
            query,
            namespace,
            trace,
            profile=profile,
            options=options,
            composition=composition,
            embedding=embedding,
            on_token=on_token,
            conversation_history=conversation_history,
            model_id=model_id,
            deep=True,
            tier2_sparql=tier2_sparql,
            exhaustive=exhaustive,
            withheld_metrics=withheld_metrics,
        )

    async def _routed_tier3(
        self,
        query: str,
        namespace: str,
        trace: TraceCollector,
        *,
        profile: dict | None,
        options: dict,
        composition: SourceComposition,
        embedding: list[float] | None,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        model_id: str | None,
        deep: bool,
        tier2_sparql: str | None = None,
        exhaustive: bool = False,
        withheld_metrics: frozenset[str] = frozenset(),
    ) -> InvokeResponse:
        """The one Tier 3 call of the routed path: standard (``deep=False``) or deep reasoning.

        Every routed Tier 3 answer gets what the cascade's does: the governed-metric
        catalog (read fail-open, so a registry error never costs the answer), the
        Tier 2 SPARQL hint when there is one, and the composition's source flags.
        """
        return await self._run_tier3(
            query,
            namespace,
            trace,
            profile=profile,
            tier2_sparql=tier2_sparql,
            metric_definitions=self._metric_catalog(namespace),
            embedding=None if not composition.has_unstructured_source else embedding,
            on_token=on_token,
            conversation_history=conversation_history,
            options=options,
            model_id=model_id,
            seed_embedding=embedding,
            has_structured_source=composition.has_structured_source,
            has_unstructured_source=composition.has_unstructured_source,
            force_deep_reasoning=deep,
            force_standard=not deep,
            exhaustive=exhaustive,
            withheld_metrics=withheld_metrics,
        )

    def _metric_catalog(self, namespace: str) -> list[dict] | None:
        """The namespace's governed-metric summaries for Tier 3's catalog, or None (fail-open)."""
        try:
            return self._metric_resolver.list_all(namespace) or None
        except Exception as exc:  # noqa: BLE001 — a registry error must not discard the answer
            logger.warning("routing_metric_catalog_failed", namespace=namespace, error_type=type(exc).__name__)
            return None

    # ── Compound and task plans (parallel executor / task orchestrator) ───────
    # A compound question's parts, and a task plan's sub-questions, are each
    # resolved by ``resolve(nested=True)`` as the original principal, so every leg
    # keeps its own preflight, route and downstream authorization. A leg that
    # raises or times out is isolated by ``run_parallel`` into a failed leg (its
    # error type only, never its message), so a per-leg failure becomes a named
    # "could not be answered" part rather than failing the whole question — the
    # design's part isolation. An ``AccessDeniedError`` is the one
    # exception: the leg runner keeps it (``run_parallel`` discards the type name
    # of a failed leg) so the compound/task caller re-raises it and the whole
    # request fails, security parity with Tier 1 and deep reasoning.

    def _ensure_deadline(self, deadline: Deadline | None) -> Deadline:
        """The request deadline for the executor, or a default-budget one for a caller that sent none."""
        return deadline if deadline is not None else Deadline.from_budget(_DEFAULT_RESOLVE_BUDGET_S)

    async def _deep_reasoning_fallback(
        self,
        query: str,
        request: InvokeRequest,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        embedding: list[float] | None,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
    ) -> InvokeResponse:
        """Run deep reasoning for a compound/task plan that cannot run (no parts, no planner, bad plan)."""
        return await self._run_agentic(
            query,
            request.namespace,
            trace,
            profile=request.profile,
            embedding=embedding,
            on_token=on_token,
            conversation_history=conversation_history,
            options=request.options,
            model_id=request.options.get("modelId") or None,
            composition=composition,
        )

    def _leg_runner(
        self,
        request: InvokeRequest,
        deadline: Deadline,
        denials: list[AccessDeniedError],
        leg_traces: dict[str, TraceCollector],
        *,
        task_step: bool = False,
        planned_parts: Mapping[str, QuestionPart] | None = None,
    ) -> Callable[[Leg], Awaitable[PartResult]]:
        """A ``run_leg`` bound to ``resolve(leg.text, nested=True)`` as the original principal.

        Each leg records into its own collector in ``leg_traces`` (keyed by leg id),
        which streams nothing: a denied leg's steps (a firewall step names the
        restricted tables) must never reach the client before the request fails.
        The caller absorbs them into the request trace only after the denial check
        (``_absorb_leg_traces``).

        An ``AccessDeniedError`` from a leg is appended to ``denials`` and re-raised,
        so ``run_parallel`` still records the leg as failed exactly as before, while
        the caller sees the denial (its type name is all the failed outcome keeps)
        and fails the whole request. ``task_step`` marks the legs of a task plan,
        which run on their own tier; compound parts leave it False.

        A schema-blind caller's leg result is scrubbed here, with the request's
        rights and the leg's own ungated SQL/SPARQL, before it is joined. Nothing
        else scrubs a nested leg: the entrypoint scrub (``main.py``) runs on the
        final composite only, whose identifier set is empty because the composite
        carries no leg's SQL. So without this, the joined answer, its structured
        rows and its sub-answers would keep the table/column/IRI names the
        single-tier path withholds. The constant-smuggling defence in particular
        must run per leg, where each statement maps to its own rows.
        """
        vis = self._request_visibility(request.namespace, request.profile)

        async def run_leg(leg: Leg) -> PartResult:
            sub_request = InvokeRequest(
                query=leg.text,
                namespace=request.namespace,
                profile=request.profile,
                options=self._nested_options(request.options),
            )
            leg_trace = TraceCollector()
            leg_traces[leg.id] = leg_trace
            try:
                response = await self.resolve(
                    sub_request,
                    trace=leg_trace,
                    deadline=deadline,
                    nested=True,
                    task_step=task_step,
                    planned_part=(planned_parts or {}).get(leg.id),
                )
            except AccessDeniedError as exc:
                denials.append(exc)
                raise
            if not vis.full:
                scrub_query_result(response.result, vis)
            return self._part_result(response.result)

        return run_leg

    @staticmethod
    def _absorb_leg_traces(trace: TraceCollector, leg_traces: dict[str, TraceCollector], legs: Sequence[str]) -> None:
        """Move the legs' steps into the request trace, in leg order, once no leg was denied."""
        for leg_id in legs:
            leg_trace = leg_traces.get(leg_id)
            if leg_trace is not None:
                trace.absorb(leg_trace)

    @staticmethod
    def _nested_options(options: dict) -> dict:
        """Options for a nested sub-question: drop the top question's reply, dimensions, pin and mode.

        A sub-question is its own question, so the top request's
        ``answersClarification`` (which would make the classifier read it as a
        reply), ``dimensions`` (which would bind the top metric's filters), any pin
        (``tierOverride`` / ``startTier``) and the ``mode`` (which would carry the
        top request's execution policy onto a sub-question that routes on its own)
        are removed. Execution tuning — ``strategy``, ``modelId`` and the debug
        flags — is kept.
        """
        dropped = {"answersClarification", "dimensions", "tierOverride", "startTier", "mode"}
        return {k: v for k, v in options.items() if k not in dropped}

    async def _run_compound(
        self,
        plan: ExecutionPlan,
        request: InvokeRequest,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        language: str | None,
        deadline: Deadline | None,
    ) -> tuple[InvokeResponse, str]:
        """Run a compound question's parts in parallel and join them with no LLM call."""
        budget = self._ensure_deadline(deadline)
        denials: list[AccessDeniedError] = []
        legs = [Leg(id=f"sq{i + 1}", text=part.text) for i, part in enumerate(plan.parts)]
        if len(legs) < 2:
            # ``decide()`` only reaches COMPOUND with more than one part; this guards
            # a malformed plan rather than losing the question.
            response = await self._deep_reasoning_fallback(
                request.query,
                request,
                trace,
                composition=composition,
                embedding=None,
                on_token=None,
                conversation_history=None,
            )
            return response, routing_metrics.OutcomeLabel.AGENTIC
        routing_metrics.record_plan_size("compound", len(legs))
        leg_traces: dict[str, TraceCollector] = {}
        # Each part as the question's classification described it, so a part whose
        # verdict is complete (one tier, an operation) is not classified again.
        planned = {f"sq{i + 1}": part for i, part in enumerate(plan.parts)}
        outcomes = await run_parallel(
            legs, self._leg_runner(request, budget, denials, leg_traces, planned_parts=planned), deadline=budget
        )
        if denials:
            # Security parity with Tier 1 and deep reasoning: an authorization denial
            # in any part fails the whole request rather than becoming a note.
            # No leg's steps were streamed, so the denied part's reason never leaves.
            raise denials[0]
        self._absorb_leg_traces(trace, leg_traces, [leg.id for leg in legs])
        joined = join_parts(outcomes, language=language)
        answer, blocked = await self._screen_output(joined.answer)
        response = self._composite_response(
            answer=answer,
            blocked=blocked,
            trace=trace,
            language=language,
            citations=joined.citations,
            documents=joined.documents,
            sql_sources=joined.sql_sources,
            structured_rows=joined.structured_rows,
            sub_answers=joined.sub_answers,
            degraded_sources=joined.degraded_sources,
            partial=joined.partial,
            outcome_code=None,
            task_plan=None,
            rationale="Compound answer joined from its parts",
        )
        return response, routing_metrics.OutcomeLabel.COMPOUND

    async def _run_task_plan(
        self,
        outcome: RouteOutcome,
        request: InvokeRequest,
        query: str,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        language: str | None,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        deadline: Deadline | None,
    ) -> tuple[InvokeResponse, str, str | None]:
        """Decompose a multi-step question, run its layers and compose one answer.

        No planner, or any ``decompose`` failure (an invalid plan included), sends
        the whole question to deep reasoning, as the design requires.
        ``AccessDeniedError`` still propagates.
        """
        budget = self._ensure_deadline(deadline)
        denials: list[AccessDeniedError] = []
        if self._task_planner is None or outcome.grounding is None:
            response = await self._deep_reasoning_fallback(
                query,
                request,
                trace,
                composition=composition,
                embedding=outcome.embedding,
                on_token=on_token,
                conversation_history=conversation_history,
            )
            return response, routing_metrics.OutcomeLabel.AGENTIC, None
        parts = outcome.intent.flags.parts if outcome.intent is not None else ()
        task_plan = None
        try:
            task_plan = await self._task_planner.decompose(query, outcome.grounding, parts, deadline=budget)
        except AccessDeniedError:
            raise
        except InvalidTaskPlanError as exc:
            # An unusable plan is an expected outcome, not a fault: deep reasoning
            # answers the whole question instead. Logged without a traceback.
            logger.info("task_decompose_unusable_plan", namespace=request.namespace, error_type=type(exc).__name__)
        except Exception:  # noqa: BLE001 — an unexpected planner failure also falls back, but is a bug to surface
            logger.warning("task_decompose_failed", namespace=request.namespace, exc_info=True)
        if task_plan is None:
            response = await self._deep_reasoning_fallback(
                query,
                request,
                trace,
                composition=composition,
                embedding=outcome.embedding,
                on_token=on_token,
                conversation_history=conversation_history,
            )
            return response, routing_metrics.OutcomeLabel.AGENTIC, None
        routing_metrics.record_plan_size("task", len(task_plan.sub_questions))
        leg_traces: dict[str, TraceCollector] = {}
        run = await run_task(
            task_plan,
            self._leg_runner(request, budget, denials, leg_traces, task_step=True),
            deadline=budget,
        )
        if denials:
            # Security parity with Tier 1 and deep reasoning: an authorization denial
            # in any step fails the whole request rather than becoming a note.
            # No step's trace was streamed, so the denied step's reason never leaves.
            raise denials[0]
        self._absorb_leg_traces(trace, leg_traces, [sq.id for sq in task_plan.sub_questions])
        task_answer = await compose_task(query, run, self._task_composer, deadline=budget, language=language)
        answer, blocked = await self._screen_output(task_answer.answer)
        response = self._composite_response(
            answer=answer,
            blocked=blocked,
            trace=trace,
            language=language,
            citations=task_answer.citations,
            documents=task_answer.documents,
            sql_sources=task_answer.sql_sources,
            structured_rows=task_answer.structured_rows,
            sub_answers=task_answer.sub_answers,
            degraded_sources=task_answer.degraded_sources,
            partial=task_answer.partial,
            outcome_code=task_answer.outcome_code,
            task_plan=task_answer.plan,
            rationale="Task plan answer composed from its sub-answers",
        )
        return response, routing_metrics.OutcomeLabel.TASK, task_plan.task_id

    def _part_result(self, result: ApiQueryResult) -> PartResult:
        """Map a nested ``resolve()`` result to a :class:`PartResult` for the join.

        A row tier (Tier 1 / Tier 2) carries ``result_rows`` and one source query;
        a prose tier (Tier 3 / deep reasoning) carries the synthesized answer and
        the document passages it cites. Citation tags and row sources are assigned
        by the join, so a row here is left to its single source ``sql:1``.
        """
        tier = int(result.tier) if result.tier else None
        rows = tuple(result.result_rows) if result.result_rows else ()
        answer = result.synthesized_answer or ""
        return PartResult(
            answer=answer,
            tier=tier,
            execution_mode=result.execution_mode,
            documents=self._part_documents(result, answer),
            sql_sources=self._part_sql_sources(result, rows),
            rows=rows,
            columns=tuple((result.metadata or {}).get("columns") or ()),
            partial=bool(result.partial),
            degraded_sources=self._degraded_source_names(result),
        )

    @staticmethod
    def _part_documents(result: ApiQueryResult, answer: str) -> tuple[CitedDocument, ...]:
        """The document passages the part's prose cites, numbered ``doc:n`` in retrieval order.

        The synthesizer numbers its ``[^doc:n]`` tags in the order chunks were
        rendered, which is ``supporting_content`` order; ``extract_citations`` keeps
        only the ids the answer actually cites, so an uncited passage is not carried
        and a tag naming nothing is dropped.

        An answer with no citation tag at all (synthesis without composition, which
        is how deep reasoning and Tier 3 answer by default) was still written from
        these passages, so all of them are carried and the join cites them for the
        part; otherwise a compound answer would lose every source its parts used.
        """
        chunks = [c for c in (result.supporting_content or []) if isinstance(c, dict)]
        if not chunks or not answer or result.guardrail_blocked:
            # A blocked part's answer is the withheld message; its passages are not carried.
            return ()
        candidates = [CitedDocument(id=f"doc:{i + 1}", content=chunk) for i, chunk in enumerate(chunks)]
        if not ANY_CITATION_TAG_RE.search(answer):
            return tuple(candidates)
        cited = {source_id for _, source_id in extract_citations(answer, {d.id for d in candidates})}
        return tuple(d for d in candidates if d.id in cited)

    @staticmethod
    def _part_sql_sources(result: ApiQueryResult, rows: tuple) -> tuple[SqlSource, ...]:
        """The one source query behind a row part's rows (``sql:1``), with its kind and gated text.

        The query text is the leaf's already schema-gated ``query_used`` /
        ``sparql_generated`` (populated only for a caller cleared to see the query);
        the response-level scrub blanks it again for a schema-blind caller.
        """
        if not rows:
            return ()
        tier = int(result.tier) if result.tier else 0
        if tier == 1:
            kind = SqlSourceKind.METRIC
        elif result.raw_sparql:
            kind = SqlSourceKind.ONTOP
        else:
            kind = SqlSourceKind.NL_TO_SQL
        query = result.query_used or result.sparql_generated or ""
        data_source_id = next((d for d in (result.data_sources or []) if d), "")
        return (SqlSource(id="sql:1", kind=kind, query=query, data_source_id=data_source_id),)

    @staticmethod
    def _degraded_source_names(result: ApiQueryResult) -> tuple[str, ...]:
        """A Tier-3 result's degraded sources as a de-duplicated string list.

        The Tier-3 assembler records them as dicts under ``metadata.degradedSources``;
        the join and the ``degradedSources`` response field carry a flat string list,
        so each is reduced to its ``source`` name.
        """
        degraded = (result.metadata or {}).get("degradedSources")
        if not isinstance(degraded, list):
            return ()
        names: list[str] = []
        for entry in degraded:
            if isinstance(entry, dict) and isinstance(entry.get("source"), str):
                names.append(entry["source"])
            elif isinstance(entry, str):
                names.append(entry)
        return tuple(dict.fromkeys(names))

    async def _screen_output(self, answer: str) -> tuple[str, bool]:
        """Screen a compound/task answer with the serve output guardrail; fail CLOSED.

        A compound join and a task per-step fallback assemble their answer with no
        synthesis call, so Bedrock never screened it. The screener runs the serve
        guardrail with ``source=OUTPUT`` — an ApplyGuardrail call, not an LLM
        generation, so a no-LLM join stays free of model calls. This is the ONLY
        screening these answers get, so a screener error fails closed: the answer is
        withheld as if the guardrail had blocked it, and the error is logged with a
        traceback. Returns ``(answer, blocked)``; with no screener or an empty
        answer there is nothing to screen, so the answer is returned unblocked.
        """
        if self._output_screener is None or not answer.strip():
            return answer, False
        # No guardrail configured right now (none at start and none set in SSM since):
        # there is nothing to screen with, as for every other Bedrock call of serve.
        has_guardrail = getattr(self._output_screener, "has_guardrail", None)
        if callable(has_guardrail) and not has_guardrail():
            return answer, False
        try:
            results = await asyncio.to_thread(self._output_screener.screen_texts, [answer], source="OUTPUT")
        except Exception as exc:  # noqa: BLE001 — fail closed: an unscreened answer is never returned
            logger.warning("output_screen_failed", error_type=type(exc).__name__, exc_info=True)
            return answer, True
        blocked = bool(results) and not results[0].passed
        return answer, blocked

    def _composite_response(
        self,
        *,
        answer: str,
        blocked: bool,
        trace: TraceCollector,
        language: str | None,
        citations: tuple[tuple[str, str], ...],
        documents: tuple[CitedDocument, ...],
        sql_sources: tuple,
        structured_rows: tuple,
        sub_answers: tuple,
        degraded_sources: tuple[str, ...],
        partial: bool,
        outcome_code: str | None,
        task_plan: object | None,
        rationale: str,
    ) -> InvokeResponse:
        """Build the :class:`InvokeResponse` for a compound or task answer.

        ``documents`` are the passages the joined/composed answer cites as
        ``[^doc:n]``, in ``doc:n`` order, so ``supporting_content`` carries them in
        the same shape Tier 3 returns and the ``doc`` citations resolve. A blocked
        answer carries only the safe message and the guardrail flag — none of the
        sources (passages included) that described the blocked content.
        """
        if blocked:
            return InvokeResponse(
                result=ApiQueryResult(
                    tier=0,
                    confidence=ConfidenceScore(score=0.0, rationale="Output withheld by the serve guardrail."),
                    synthesized_answer=_output_blocked_answer(language),
                    guardrail_blocked=True,
                    partial=partial,
                    trace=trace.steps,
                )
            )
        score = 0.0 if not answer.strip() else (0.6 if partial else 1.0)
        # Deep reasoning if any part or step ran the loop, standard otherwise;
        # None lets ``_stamp_execution_mode`` fall it back to standard.
        deep = any(s.execution_mode == Mode.DEEP_REASONING.value for s in sub_answers)
        result = ApiQueryResult(
            tier=0,
            confidence=ConfidenceScore(score=score, rationale=rationale),
            synthesized_answer=answer or None,
            citations=self._citation_models(citations) or None,
            # ``doc:n`` passages in retrieval order: the nth entry is ``doc:n``, as
            # the join renumbered them, so a ``[^doc:n]`` tag names this list's nth.
            supporting_content=[dict(d.content) for d in documents] or None,
            structured_rows=self._structured_row_models(structured_rows) or None,
            sql_sources=self._sql_source_models(sql_sources) or None,
            sub_answers=self._sub_answer_models(sub_answers) or None,
            task_plan=self._task_plan_model(task_plan),
            degraded_sources=list(degraded_sources) or None,
            partial=partial,
            outcome_code=outcome_code,
            execution_mode=Mode.DEEP_REASONING.value if deep else None,
            trace=trace.steps,
        )
        return InvokeResponse(result=result)

    @staticmethod
    def _citation_models(citations: tuple[tuple[str, str], ...]) -> list[CitationModel]:
        """Map ``(kind, "kind:n")`` citation pairs to the response ``Citation`` model."""
        return [CitationModel(source_type=kind, source_id=source_id) for kind, source_id in citations]

    @staticmethod
    def _sql_source_models(sources: tuple) -> list[SqlSourceModel]:
        """Map ``SqlSource`` records to the response model; a blank query serializes as absent."""
        return [
            SqlSourceModel(
                id=source.id,
                kind=source.kind.value,
                query=source.query or None,
                data_source_id=source.data_source_id or None,
            )
            for source in sources
        ]

    @staticmethod
    def _structured_row_models(rows: tuple) -> list[StructuredRowModel]:
        """Map ``StructuredRow`` records to the response model."""
        return [StructuredRowModel(values=dict(row.values), sql_source_id=row.sql_source_id) for row in rows]

    @staticmethod
    def _sub_answer_models(sub_answers: tuple) -> list[SubAnswerModel]:
        """Map ``SubAnswer`` records (one per part or sub-question) to the response model."""
        return [
            SubAnswerModel(
                id=sub.id,
                question=sub.question,
                answer=sub.answer or None,
                tier=sub.tier,
                execution_mode=sub.execution_mode,
                citations=[CitationModel(source_type=k, source_id=i) for k, i in sub.citations] or None,
                partial=sub.partial,
            )
            for sub in sub_answers
        ]

    @staticmethod
    def _task_plan_model(task_plan: object | None) -> TaskPlanModel | None:
        """Map a :class:`TaskPlan` (the plan as run) to the response model, or ``None`` for a compound join."""
        if task_plan is None:
            return None
        return TaskPlanModel(
            task_id=task_plan.task_id,
            sub_questions=[
                SubQuestionModel(id=sq.id, text=sq.text, depends_on=list(sq.depends_on) or None)
                for sq in task_plan.sub_questions
            ],
        )

    async def _run_one_tier(
        self,
        tier: Tier,
        request: InvokeRequest,
        query: str,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        embedding: list[float] | None,
        model_id: str | None,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        deadline: Deadline | None,
        authorization: str | None = None,
    ) -> InvokeResponse | None:
        """Run one tier on its own for the execution-error fallback; ``None`` when it does not answer."""
        if tier is Tier.METRIC:
            # Same full base Tier-1 path as the primary routed metric branch: graph
            # Tier 1 first on an RDF namespace, then the fragment and metric SQL steps.
            gating = await self._resolve_source_gating(request.namespace, None, trace, record=False)
            # Match on the query that actually runs (a clarification reply or opt-out
            # rewrites it), not the request's original ambiguous text.
            tier1_request = request if query == request.query else request.model_copy(update={"query": query})
            result, _, _, _ = await self._run_tier1_routes(
                tier1_request, gating, None, 1, trace, model_id, authorization, deadline
            )
            return result
        if tier is Tier.STRUCTURED:
            response, _ = await self._run_tier2(
                query,
                request.namespace,
                request.profile,
                request.options,
                trace,
                embedding=embedding,
                strategy_selection=self._resolve_strategy_selection(request.options, None) or DEFAULT_STRATEGY,
                tier_override=None,
                model_id=model_id,
                deadline=deadline,
                has_unstructured_source=composition.has_unstructured_source,
                structured_backends=composition.structured_backends,
            )
            return response
        return await self._routed_tier3(
            query,
            request.namespace,
            trace,
            profile=request.profile,
            options=request.options,
            composition=composition,
            embedding=embedding,
            on_token=on_token,
            conversation_history=conversation_history,
            model_id=model_id,
            deep=False,
        )

    async def _execution_error_fallback(
        self,
        failed_tier: Tier,
        request: InvokeRequest,
        query: str,
        trace: TraceCollector,
        *,
        composition: SourceComposition,
        embedding: list[float] | None,
        model_id: str | None,
        on_token: Callable[[str], Awaitable[None]] | None,
        conversation_history: list[dict[str, str]] | None,
        deadline: Deadline | None,
        documents_relevant: bool,
        error: Exception,
        authorization: str | None = None,
        attempts: _TierAttempts | None = None,
    ) -> tuple[InvokeResponse, str]:
        """Fall back when the chosen tier RAISES.

        To deep reasoning when the document search found a relevant document;
        otherwise to the remaining runnable tiers in cascade order, and finally to
        deep reasoning. Every tier the plan already ran is skipped, and deep
        reasoning too if it already ran. A compound part or task step never falls
        back to deep reasoning; with nothing else to run, its error is re-raised and
        the part is reported as not answered. ``AccessDeniedError`` and client errors
        from a fallback tier still propagate; another server-side error there is
        skipped to the next tier.
        """
        attempts = attempts if attempts is not None else _TierAttempts(tiers=[failed_tier])
        raised_tier = attempts.tiers[-1] if attempts.tiers else failed_tier
        logger.warning(
            "routing_execution_error_fallback",
            namespace=request.namespace,
            failed_tier=raised_tier.value,
            planned_tier=failed_tier.value,
            deep_reasoning_raised=attempts.deep,
            error_type=type(error).__name__,
        )
        tried = {failed_tier, *attempts.tiers}
        deep_allowed = not attempts.part and not attempts.deep
        # The outcome label carries the error kind; ``_log_route`` splits it
        # into the ``outcome`` and ``error_kind`` fields of the routing record.
        label = routing_metrics.with_kind(routing_metrics.OutcomeLabel.EXECUTION_ERROR_FALLBACK, type(error).__name__)
        if documents_relevant and deep_allowed:
            response = await self._run_agentic(
                query,
                request.namespace,
                trace,
                profile=request.profile,
                embedding=embedding,
                on_token=on_token,
                conversation_history=conversation_history,
                options=request.options,
                model_id=model_id,
                composition=composition,
                withheld_metrics=attempts.withheld_metrics,
            )
            return response, label

        allowed = self._composition_allowed_tiers(composition)
        for tier in (Tier.METRIC, Tier.STRUCTURED, Tier.KNOWLEDGE):
            if tier in tried or tier not in allowed:
                continue
            try:
                response = await self._run_one_tier(
                    tier,
                    request,
                    query,
                    trace,
                    composition=composition,
                    embedding=embedding,
                    model_id=model_id,
                    on_token=on_token,
                    conversation_history=conversation_history,
                    deadline=deadline,
                    authorization=authorization,
                )
            except AccessDeniedError:
                raise
            except ServeError as exc:
                if exc.status_code < 500:
                    raise
                logger.warning(
                    "routing_fallback_tier_failed",
                    namespace=request.namespace,
                    tier=tier.value,
                    error_type=type(exc).__name__,
                    exc_info=True,
                )
                continue
            except Exception as exc:  # noqa: BLE001 — another execution error: try the next runnable tier
                logger.warning(
                    "routing_fallback_tier_failed",
                    namespace=request.namespace,
                    tier=tier.value,
                    error_type=type(exc).__name__,
                    exc_info=True,
                )
                continue
            if response is not None:
                return response, label

        if not deep_allowed:
            raise error
        response = await self._run_agentic(
            query,
            request.namespace,
            trace,
            profile=request.profile,
            embedding=embedding,
            on_token=on_token,
            conversation_history=conversation_history,
            options=request.options,
            model_id=model_id,
            composition=composition,
            withheld_metrics=attempts.withheld_metrics,
        )
        return response, label

    @staticmethod
    def _tier3_found_nothing(result: ApiQueryResult) -> bool:
        """Whether a standard Tier-3 answer found no relevant passage (no chunks, no graph).

        ``supporting_content`` is ``None`` only when the caller opted out of it; that
        is treated as "found something" so hiding chunks never forces a re-route.
        """
        if result.supporting_content is None:
            return False
        if result.supporting_content:
            return False
        graph = result.graph_context or {}
        entities = graph.get("entities") if isinstance(graph, dict) else None
        return not entities

    @staticmethod
    def _tier3_could_not_answer(result: ApiQueryResult) -> bool:
        """Whether Tier 3 synthesized a "could not answer from the context" refusal.

        Carried on the result as a never-serialized signal (see
        ``QueryResult.could_not_answer``), set from the synthesizer's [NO_ANSWER]
        marker. Distinct from ``_tier3_found_nothing``: here Tier 3 DID retrieve
        passages but none answered the question. A partial answer does not set it.
        """
        return getattr(result, "could_not_answer", False)

    @staticmethod
    def _tier3_insufficient_context(result: ApiQueryResult) -> bool:
        """Whether Tier 3 answered but marked the retrieved context insufficient.

        Carried on the result as a never-serialized signal (see
        ``QueryResult.insufficient_context``), set from the synthesizer's
        [INSUFFICIENT_CONTEXT] marker. Like ``_tier3_could_not_answer`` it gives the
        question one deep-reasoning attempt, but here Tier 3 DID retrieve relevant
        passages and they simply lacked the fact asked for (a hedge: "cannot be
        determined / is not specified"), whereas ``_tier3_could_not_answer`` means none
        of the context was relevant. A correct bounded answer sets neither.
        """
        return getattr(result, "insufficient_context", False)

    def _clarify_response(self, plan: ExecutionPlan, trace: TraceCollector, namespace: str) -> InvokeResponse:
        """A CLARIFY plan's response: the clarification field and its prose, and log the id."""
        clarification_id = new_clarification_id()
        result = clarification_result(plan.clarification, trace=trace.steps, clarification_id=clarification_id)
        logger.info("routing_clarification", namespace=namespace, clarification_id=clarification_id)
        return InvokeResponse(result=result)

    def _no_source_response(self, trace: TraceCollector, language: str | None) -> InvokeResponse:
        """A NO_SOURCE plan's response: the outcome code and a one-line answer, no LLM."""
        result = ApiQueryResult(
            tier=0,
            confidence=ConfidenceScore(score=0.0, rationale="No source in this namespace can answer the question."),
            synthesized_answer=_no_source_answer(language),
            outcome_code="NO_ANSWERING_SOURCE",
            trace=trace.steps,
        )
        return InvokeResponse(result=result)

    def _empty_result_response(self, trace: TraceCollector, *, tier: int) -> InvokeResponse:
        """A confident-empty response for a tier that matched nothing to run (no invented prose)."""
        result = ApiQueryResult(
            tier=tier,
            confidence=ConfidenceScore(score=0.0, rationale="No matching result."),
            result_rows=[],
            trace=trace.steps,
        )
        return InvokeResponse(result=result)

    def _stamp_metadata(
        self, response: InvokeResponse, request: InvokeRequest, model_id: str | None = None, *, with_model: bool = True
    ) -> None:
        """Fill the namespace, model and principal a routed answer's tier did not record.

        A tier's assembler sets them; a clarification, a "no source" answer and a
        compound or task answer are built without one, so the rationale panel
        showed them blank. Keys a tier already set are kept. ``with_model=False``
        leaves the model out for an answer no answering model wrote.
        """
        base = self._assembler.base_metadata(request.namespace, display_principal(request.profile), model_id)
        if not with_model:
            base.pop("modelId", None)
        response.result.metadata = {**base, **(response.result.metadata or {})}

    def _stamp_execution_mode(self, response: InvokeResponse) -> None:
        """Label a routed answer ``standard`` unless the deep-reasoning loop already set it."""
        if response.result.execution_mode is None:
            response.result.execution_mode = Mode.STANDARD.value

    @staticmethod
    def _apply_interpretation(response: InvokeResponse, outcome: RouteOutcome, language: str | None) -> None:
        """Prepend the "answered as" note when a reply or opt-out settled an ambiguous question."""
        if outcome.interpretation is None:
            return
        note = interpretation_note(outcome.interpretation, language)
        answer = response.result.synthesized_answer
        response.result.synthesized_answer = f"{note}\n\n{answer}" if answer else note

    def _record_routing_select(self, trace: TraceCollector, outcome: RouteOutcome) -> None:
        """Record one ROUTING_SELECT trace step with the routing-time fields (no query text)."""
        log = outcome.log
        detail: dict = {
            "planType": log.plan_type.value if log.plan_type else None,
            "tiers": [t.value for t in log.tiers],
            "intentTiers": [t.value for t in log.intent_tiers],
            "operation": log.operation.value if log.operation else None,
            "complex": log.complex,
            "exhaustive": log.exhaustive,
            "ambiguous": log.ambiguous,
            "relation": log.relation.value if log.relation else None,
            "relationOverturned": (log.relation_overturned.rule.value if log.relation_overturned else None),
            "concepts": list(log.concepts),
            "relevantDocs": log.relevant_docs,
            "topScore": log.top_score,
            "entitiesKept": list(log.entities_kept),
            "reconcileDropped": [t.value for t in log.reconcile_dropped],
            "fastPath": log.fast_path,
            "parts": [
                {
                    "index": p.index,
                    "tiers": [t.value for t in p.tiers],
                    "metrics": list(p.metrics),
                    "concepts": list(p.concepts),
                }
                for p in log.parts
            ],
        }
        if log.router_error:
            # The router failed, so the cascade answers: the trace says so, as the
            # routing log and the RoutedRequests metric do.
            detail["outcome"] = routing_metrics.OutcomeLabel.ROUTER_ERROR.value
            trace.record(StepId.ROUTING_SELECT, "error", 0, detail=detail)
            return
        trace.record(StepId.ROUTING_SELECT, "success", 0, detail=detail)

    def _log_route(
        self, outcome: RouteOutcome, *, outcome_label: str, task_id: str | None = None, part: bool = False
    ) -> None:
        """One operator log record per routed request, with the routing-record fields and the outcome.

        An execution-error fallback passes its label as ``execution-error-fallback:<ErrorKind>``;
        it is split into the ``outcome`` and ``error_kind`` fields here. A
        compound or task plan adds its ``task_id``; each part's or sub-question's own
        ``sub_question_id`` is logged by the parallel executor and task runner
        (``parallel_leg_*`` / ``task_run``), keyed by the same leg id.
        """
        outcome_name, _, error_kind = outcome_label.partition(":")
        log = outcome.log
        logger.info(
            "routing_select",
            plan_type=log.plan_type.value if log.plan_type else None,
            tiers=[t.value for t in log.tiers],
            operation=log.operation.value if log.operation else None,
            ambiguous=log.ambiguous,
            relevant_docs=log.relevant_docs,
            top_score=log.top_score,
            fast_path=log.fast_path,
            reconcile_dropped=[t.value for t in log.reconcile_dropped],
            outcome=outcome_name,
            error_kind=error_kind or None,
            task_id=task_id,
        )
        routing_metrics.record_routed(
            log.plan_type.value if log.plan_type else None, outcome_label, part=part, fast_path=log.fast_path
        )

    def authorize_namespace(self, namespace: str, profile: dict) -> FirewallResult:
        """Coarse "may this principal query this namespace?" admission decision.

        Delegates to the SQL firewall's Cedar gate so there is exactly one policy
        source/cache. This is the single authorization point for the retrieval
        surfaces that never build SQL — the isolated kbSearch/graphTraverse/
        translate actions and the Tier-3 path — which otherwise reach a data sink
        without any namespace authorization (CWE-862). The Tier-1/2 SQL path
        keeps its own firewall.evaluate() gate; this runs upstream of dispatch.
        """
        return self._firewall.authorize_namespace(namespace, profile)

    @staticmethod
    def _debug_info_requested(options: dict | None) -> bool:
        """Whether the caller opted in to schema artifacts (``includeDebugInfo=true``)."""
        return (options or {}).get("includeDebugInfo", False) is True

    def artifact_gates_for(self, request: InvokeRequest) -> tuple[bool, bool]:
        """``(include_sql, include_sparql)`` for ``request``: the gates the structured call and graph Tier 1 receive."""
        return (
            self._resolve_include_sql(request.options, request.namespace, request.profile),
            self._resolve_include_sparql(request.options, request.namespace, request.profile),
        )

    # ADR gating B: each schema artifact is returned only when the caller BOTH
    # opted in (``includeDebugInfo=true``) AND holds the right for the schema the
    # artifact discloses — the SQL (``query_used``, table/column names) needs
    # ``viewSource``; the SPARQL (``sparql_generated``, ontology classes and
    # properties) needs ``viewOntology``. A schema-blind role (``data-analyst``)
    # holds neither, so it never receives either artifact, even with the flag.
    # Both fail CLOSED: the firewall returns False on evaluator error.

    def schema_visibility(self, namespace: str, profile: dict | None) -> SchemaVisibility:
        """The caller's schema rights (``viewSource`` / ``viewOntology``), fail-closed.

        Used by the serve entrypoint to scrub every response that can carry
        schema (see :mod:`coa_serve.schema_visibility`).
        """
        return resolve_schema_visibility(self._firewall, namespace, profile or {})

    def _request_visibility(self, namespace: str, profile: dict | None) -> SchemaVisibility:
        """The caller's schema visibility, from the request scope or a fail-closed probe.

        The serve entrypoint publishes the visibility it resolved for the request
        (``schema_visibility_scope``), which a nested leg inherits, so no second
        Cedar evaluation runs on the event loop. Outside a scope (a direct
        orchestrator test) it is resolved through the firewall, which fails closed.
        """
        vis = request_schema_visibility(namespace)
        return vis if vis is not None else self.schema_visibility(namespace, profile)

    def _resolve_include_sql(self, options: dict | None, namespace: str, profile: dict | None) -> bool:
        """Whether the generated SQL artifact may be returned (opt-in AND ``viewSource``).

        Reuses the visibility the serve entrypoint already resolved for this
        request (no second Cedar evaluation on the event loop); without one it
        asks the firewall, which fails closed.
        """
        if not self._debug_info_requested(options):
            return False
        vis = request_schema_visibility(namespace)
        return vis.source if vis is not None else self._firewall.can_view_source(namespace, profile)

    def _resolve_include_sparql(self, options: dict | None, namespace: str, profile: dict | None) -> bool:
        """Whether the generated SPARQL artifact may be returned (opt-in AND ``viewOntology``)."""
        if not self._debug_info_requested(options):
            return False
        vis = request_schema_visibility(namespace)
        return vis.ontology if vis is not None else self._firewall.can_view_ontology(namespace, profile)

    @staticmethod
    def _should_run_tier1(tier_override: int | None, start_tier: int, gating: TierGating) -> bool:
        """Tier 1 runs on the automatic path or a Tier-1 pin, unless gated out."""
        if gating.skip_tier1:
            return False
        return (tier_override is None or tier_override == 1) and start_tier <= 1

    @property
    def _tier1_reads_graph_sources(self) -> bool:
        """Whether Tier 1 has anything to run on a graph source: graph or governed Tier 1, or a SPARQL metric runner."""
        return (
            self._graph_tier1 is not None or self._governed_tier1 is not None or self._sparql_metric_runner is not None
        )

    def _sparql_metrics_only(self, tier_override: int | None, start_tier: int, gating: TierGating) -> bool:
        """Whether Tier 1's legacy path runs for SPARQL metrics alone: a namespace whose only backend is a graph.

        Such a namespace has nothing for a SQL metric to run on, but a SPARQL metric runs on its graph source. Only
        when a SPARQL runner exists, on the automatic path or a Tier-1 pin.
        """
        backends = gating.structured_backends
        return (
            self._sparql_metric_runner is not None
            and backends is not None
            and StructuredBackend.RDF_SPARQL in backends
            and StructuredBackend.SQL not in backends
            and (tier_override is None or tier_override == 1)
            and start_tier <= 1
        )

    async def _run_governed_tier1(
        self,
        request: InvokeRequest,
        authorization: str | None,
        trace: TraceCollector,
        deadline: Deadline | None,
    ) -> GovernedOutcome:
        """Governed Tier 1, the one entry every path uses: the cascade, the routed Metric plan and the previews.

        Its answer comes from the EvaluateMetrics route, so it is guarded as every metric-engine answer is
        (``guard_unvalidated_answer``): the skip is recorded, and under blocking the rows are withheld.
        """
        assert self._governed_tier1 is not None
        include_sql, include_sparql = self.artifact_gates_for(request)
        governed = await self._governed_tier1.resolve(
            request, authorization, trace, deadline, include_sql=include_sql, include_sparql=include_sparql
        )
        if governed.response is None:
            return governed
        guarded = await self.guard_unvalidated_answer(governed.response, request.options, request.namespace, trace)
        return replace(governed, response=guarded)

    async def _run_tier1_routes(
        self,
        request: InvokeRequest,
        gating: TierGating,
        tier_override: int | None,
        start_tier: int,
        trace: TraceCollector,
        model_id: str | None,
        authorization: str | None,
        deadline: Deadline | None,
    ) -> tuple[InvokeResponse | None, DeclinedMetricContext | None, list[dict] | None, dict[str, Any] | None]:
        """Governed Tier 1, then the SQL Tier-1 steps: ``(response, declined_metric, metric_definitions, refusal)``.

        The same order as the cascade, so a routed Metric plan reaches exactly the Tier 1 the cascade would. Governed
        Tier 1 (segments over SQL or graph, answered by the EvaluateMetrics route) runs first. A question it shaped
        but did not answer goes on to Tier 2 without the legacy metric path, which must not answer what the governed
        step declined; ``refusal`` is then why, for the answer of the later tier. Without governed Tier 1 wired,
        the graph route runs in its place. The SQL steps follow for a namespace with a SQL backend.
        """
        recognised = False
        refusal: dict[str, Any] | None = None
        graph = GraphOutcome()
        if self._governed_tier1 is not None:
            if self._should_run_tier1(tier_override, start_tier, gating):
                governed = await self._run_governed_tier1(request, authorization, trace, deadline)
                if governed.response is not None:
                    return governed.response, None, None, None
                recognised = governed.recognised
                refusal = governed.refusal.metadata() if governed.refusal is not None else None
        else:
            graph = await self._run_graph_tier1(
                request, gating, tier_override, start_tier, trace, authorization, deadline
            )
            if graph.response is not None:
                guarded = await self.guard_unvalidated_answer(graph.response, request.options, request.namespace, trace)
                return guarded, None, None, None
            recognised = graph.recognised
        if not self._should_run_tier1(tier_override, start_tier, gating):
            return None, graph.declined, None, refusal
        if not gating.has_sql_backend:
            # A graph-only namespace: governed or graph Tier 1 ran, and Tier 3 still gets the metric definitions.
            declined = graph.declined
            if not recognised and self._sparql_metrics_only(tier_override, start_tier, gating):
                # The legacy path answers this namespace's SPARQL metrics only. A question naming none leaves no trace
                # and goes on exactly as it did before SPARQL metrics existed.
                result, metric_declined = await self._run_tier1_metric(
                    request.query,
                    request.namespace,
                    request.profile,
                    request.options,
                    trace,
                    model_id,
                    deadline,
                    sparql_only=True,
                )
                if result:
                    return result, None, None, None
                declined = metric_declined or declined
            return None, declined, self._metric_resolver.list_all(request.namespace) or None, refusal
        if recognised and self._governed_tier1 is not None:
            return None, None, None, refusal  # the legacy metric path must not answer what governed Tier 1 declined
        core = _CoreDeclines()
        if recognised:
            core.close("graph Tier 1 recognised the question")
        result, declined = await self._run_tier1(
            request.query,
            request.namespace,
            request.profile,
            request.options,
            trace,
            model_id=model_id,
            deadline=deadline,
            core=core,
        )
        if result:
            return result, None, None, None
        # The grant's scope is applied where Tier 3 reads the catalog (_run_tier3), as for every other path.
        return None, declined or graph.declined, self._metric_resolver.list_all(request.namespace) or None, refusal

    async def _run_graph_tier1(
        self,
        request: InvokeRequest,
        gating: TierGating,
        tier_override: int | None,
        start_tier: int,
        trace: TraceCollector,
        authorization: str | None,
        deadline: Deadline | None,
    ) -> GraphOutcome:
        """Graph Tier 1 on a namespace with an RDF_SPARQL backend; an empty outcome everywhere else.

        Gated on the graph backend itself; Tier 1 is kept for a graph-only namespace,
        and the SQL steps after it check ``has_sql_backend``.
        """
        backends = gating.structured_backends or frozenset()
        if self._graph_tier1 is None or StructuredBackend.RDF_SPARQL not in backends or is_answering_as_asked():
            # The graph binder cannot tell a follow-up fragment from a complete question: it answers the rewrite only.
            return GraphOutcome()
        if not self._should_run_tier1(tier_override, start_tier, gating):
            return GraphOutcome()
        include_sql, include_sparql = self.artifact_gates_for(request)
        return await self._graph_tier1.resolve(
            request,
            authorization,
            trace,
            deadline,
            include_sql=include_sql,
            include_sparql=include_sparql,
        )

    @staticmethod
    def _should_run_tier3(tier_override: int | None) -> bool:
        """Tier 3 is the fallback: it runs on the automatic path or a Tier-3 pin."""
        return tier_override is None or tier_override == 3

    @staticmethod
    def _unhandled_qualifier(metric_match: MetricMatch, options: dict) -> str:
        """Return the part of the question Tier-1 cannot honour, or ``""``.

        Tier-1 executes the matched metric's SQL verbatim and parses no filter,
        grouping, or time window from the question, so any unconsumed text is a
        qualifier it would silently drop.

        Not unhandled: a request carrying ``options.dimensions`` (the supported
        filter channel), or a ``tierOverride=1`` pin (only the automatic path
        re-routes).
        """
        if not metric_match.residual:
            return ""
        if options.get("dimensions"):
            return ""
        if options.get("tierOverride") == 1:
            return ""
        return metric_match.residual

    async def _should_run_tier2(
        self,
        strategy: StrategyOption | None,
        gating: TierGating,
        tier_override: int | None,
        options: dict,
        query: str,
        namespace: str,
        query_embedding: list[float] | None,
        trace: TraceCollector,
    ) -> bool:
        """Single Tier-2 run/skip decision, folding every skip reason into one bool.

        Skips Tier 2 when:
          • no strategy was selected (caller pinned Tier 1/3 or startTier > 2), or
          • namespace source-composition gating ruled it out (no DATABASE source), or
          • per-query pruning proves it useless (this query's ontology classes are
            all unmapped, so NL→SQL/SPARQL cannot be generated).

        The per-query pruner runs ONLY on the automatic path — never when a
        tierOverride or an explicit strategy is set (both are caller intent the
        optimization must not override).
        """
        if strategy is None or gating.skip_tier2:
            return False

        if self._tier2_skip_evaluator is None or tier_override is not None or self._has_explicit_strategy(options):
            return True

        decision = await self._tier2_skip_evaluator.should_skip_tier2(query, namespace, query_embedding, trace=trace)
        return decision is not Tier2SkipDecision.SKIP

    async def _embed_query(
        self,
        query: str,
        tier_override: int | None,
        trace: TraceCollector,
    ) -> list[float] | None:
        """Embed the query for Tier 2/3, tracing the call.

        Returns None when no embedding is needed (a Tier-1-only pin), the Bedrock
        client is absent, or embedding fails.
        """
        # Only Tier 2 and Tier 3 consume the embedding; a Tier-1 pin needs none.
        if self._bedrock_client is None or tier_override == 1:
            return None

        embed_start = time.perf_counter()
        try:
            embedding = await self._bedrock_client.embed(query)
            trace.record(
                StepId.QUERY_EMBED,
                "success",
                int((time.perf_counter() - embed_start) * 1000),
                detail={"dimensions": len(embedding)},
                tool_used="bedrock",
            )
            return embedding
        except Exception as e:
            # Trace carries only the exception type — raw str(e) can leak internal
            # detail to the client; full error stays in logs.
            trace.record(
                StepId.QUERY_EMBED,
                "error",
                int((time.perf_counter() - embed_start) * 1000),
                detail={"error": type(e).__name__},
                tool_used="bedrock",
            )
            logger.warning("embedding_generation_failed", error=str(e))
            return None

    async def _resolve_seed_uris(
        self, embedding: list[float] | None, namespace: str, *, hide_governed: bool = False
    ) -> list[str]:
        """Resolve ontology-concept seed URIs for Tier-3 URI-hop graph traversal.

        Runs the same multilingual ontology-concept vector search Tier 2 uses, so a
        non-Latin query, which the ASCII-only keyword traverser drops, still seeds
        graph traversal. Fail-open: returns [] when the ontology index or vector
        client is unconfigured, the embedding is missing, or the search errors.

        ``hide_governed`` (a caller whose grant declares ``allowedMetrics``) drops
        seeds that are governed metrics (``urn:<prefix>:<namespace>:metric:``).

        The vector client returns the base VectorHit (clients/base.py), whose
        entity type and URI live in ``metadata`` under ``entity_type`` /
        ``entity_uri`` (stamped at ingest) — NOT the typed Tier-2 VectorHit.
        """
        if not self._vector_client or not self._oss_ontology_index or embedding is None:
            return []
        try:
            index_name = ontology_vector_index_name(self._oss_ontology_index, namespace)
            # Bound the seed search by the same timeout Tier 3's other retrieval
            # sub-steps use, so a slow AOSS collection cannot stall the request on
            # the 60s OpenSearch client default. Timeout fails open like any other
            # error → keyword-branch fallback.
            hits = await asyncio.wait_for(
                self._vector_client.search(embedding, namespace=namespace, top_k=10, index=index_name),
                timeout=VECTOR_SEARCH_TIMEOUT_S,
            )
        except Exception as e:  # service boundary (incl. TimeoutError): never let seeding break Tier 3
            logger.warning("tier3_seed_uri_search_failed", error=str(e))
            return []
        uris: list[str] = []
        governed = f"urn:{URN_PREFIX}:{namespace}:metric:" if hide_governed else None
        for h in hits:
            if h.metadata.get("entity_type") in ("class", "property"):
                uri = h.metadata.get("entity_uri", "")
                if uri and not (governed and uri.startswith(governed)):
                    uris.append(uri)
        logger.info("tier3_seed_uris_resolved", count=len(uris), namespace=namespace, seed_uris=uris[:10])
        return uris

    async def _resolve_source_gating(
        self,
        namespace: str,
        tier_override: int | None,
        trace: TraceCollector,
        *,
        record: bool = True,
    ) -> TierGating:
        """Decide which tiers to skip based on the namespace's source composition.

        Returns a :class:`TierGating` (all-False = skip nothing).

        Tier 1 needs a SQL source and Tier 2 any structured source (see
        :meth:`TierGating.from_composition`).

        Fail-open: no registry configured, an explicit ``tierOverride``, or an
        unknown composition skips nothing; only a positive zero-count signal
        (``has_* == False``) skips. The result is traced (ROUTING_SELECT) only when
        something is skipped, and never with ``record=False``: a routed request
        already has its one ROUTING_SELECT record.
        """
        if self._sources_registry is None:
            return TierGating()

        try:
            composition: SourceComposition = await self._sources_registry.get_source_composition(namespace)
        except Exception as e:  # defensive: any unexpected error must fail open
            logger.warning("source_gating_lookup_failed", namespace=namespace, error=type(e).__name__)
            return TierGating()

        # A pin or an uncertain read skips nothing, but strategy selection still
        # needs the backends — a graph-only namespace pinned to Tier 2 must get the
        # SPARQL strategy. (An unknown composition reports {SQL}: fail safe.)
        if tier_override is not None or composition.unknown:
            return TierGating(structured_backends=composition.structured_backends or None)

        gating = TierGating.from_composition(composition, graph_tier1=self._tier1_reads_graph_sources)

        if gating.any_skipped and record:
            logger.info(
                "source_composition_gating",
                namespace=namespace,
                has_structured_source=composition.has_structured_source,
                has_unstructured_source=composition.has_unstructured_source,
                skipped=gating.skipped,
            )
            trace.record(
                StepId.ROUTING_SELECT,
                "success",
                0,
                detail={
                    "gating": "source_composition",
                    "hasStructuredSource": composition.has_structured_source,
                    "hasUnstructuredSource": composition.has_unstructured_source,
                    "skipped": gating.skipped,
                },
            )

        return gating

    # Strategy values a caller can explicitly pin via options["strategy"]. An
    # explicit pin is user intent and must never be silently overridden by an
    # automatic optimization (tier gating / per-query Tier-2 pruning).
    _EXPLICIT_STRATEGY_OPTIONS = frozenset(
        {
            StrategyOption.BEST,
            StrategyOption.ONTOP,
            StrategyOption.NL_TO_SQL,
            StrategyOption.ONTOP_FIRST,
            StrategyOption.NL_TO_SQL_FIRST,
            StrategyOption.DEEP_REASONING,
            StrategyOption.NL_TO_SPARQL,
        }
    )

    @classmethod
    def _explicit_strategy(cls, options: dict) -> StrategyOption | None:
        """The Tier-2 strategy the caller pinned, if any."""
        strategy = normalize_strategy_option(options.get("strategy"))
        return strategy if strategy in cls._EXPLICIT_STRATEGY_OPTIONS else None

    @classmethod
    def _has_explicit_strategy(cls, options: dict) -> bool:
        """True when the caller pinned a specific Tier-2 strategy."""
        return cls._explicit_strategy(options) is not None

    @classmethod
    def _resolve_strategy_selection(cls, options: dict, tier_override: int | None) -> StrategyOption | None:
        """Which Tier-2 strategy to run, or ``None`` if Tier 2 should not run.

        ``None`` means "no structured strategy applies" (a Tier-1/3 pin, or
        startTier > 2) — the caller then skips Tier 2. This never encodes a
        capability skip (gating / per-query pruning); those are decided in
        ``_should_run_tier2``.
        """
        # An explicit strategy pin takes highest precedence (caller intent).
        strategy = cls._explicit_strategy(options)
        if strategy is not None:
            return strategy

        # tierOverride=2 pins Tier 2 with the default strategy (no Tier-3 fallback).
        if tier_override == 2:
            return DEFAULT_STRATEGY

        # tierOverride=1/3, or startTier past Tier 2 → Tier 2 does not run.
        if tier_override in (1, 3) or options.get("startTier", 1) > 2:
            return None

        return DEFAULT_STRATEGY

    async def _preview(
        self,
        request: InvokeRequest,
        gating: TierGating,
        trace: TraceCollector,
        authorization: str | None,
        deadline: Deadline | None,
    ) -> InvokeResponse:
        """Generate a statement through the Tier 1 preview paths. Tier 2, retrieval and reasoning require execution."""
        options = request.options
        tier = options.get("tierOverride")
        if tier == 3 or (tier is None and self._is_deep_reasoning_engaged(options)):
            return preview_response(3, trace, reason="This mode requires retrieval to produce an answer.")
        if self._should_run_tier1(tier, options.get("startTier", 1), gating):
            response, _ = await self._preview_tier1(request, gating, trace, authorization, deadline)
            if response is not None:
                return response
        # Tier 2 writes its statement through a run of its own checks and a model call that may read the source, so
        # nothing is generated there without execution.
        return preview_response(tier or 2, trace, reason="No statement could be generated without execution.")

    async def _preview_tier1(
        self,
        request: InvokeRequest,
        gating: TierGating,
        trace: TraceCollector,
        authorization: str | None,
        deadline: Deadline | None,
    ) -> tuple[InvokeResponse | None, DeclinedMetricContext | None]:
        """Use governed compile or an authorized SQL template. Cold value discovery requires a source read."""
        options = request.options
        if not self._should_run_tier1(options.get("tierOverride"), options.get("startTier", 1), gating):
            return None, None
        if self._governed_tier1 is not None:
            governed = await self._run_governed_tier1(request, authorization, trace, deadline)
            if governed.response is not None or governed.recognised:
                return governed.response, None
            graph = GraphOutcome()
            if not gating.has_sql_backend:
                return None, None
        else:
            graph = await self._run_graph_tier1(
                request,
                gating,
                options.get("tierOverride"),
                options.get("startTier", 1),
                trace,
                authorization,
                deadline,
            )
            if graph.response is not None or not gating.has_sql_backend:
                return graph.response, graph.declined
        if self._value_provider is not None:
            await self._metric_resolver.ensure_namespace_loaded(request.namespace)
            definitions = self._metric_resolver.fragment_definitions(request.namespace)
            if definitions:
                response, declined = await self._preview_mixed_catalog(request, definitions, trace, deadline)
                return response, declined or graph.declined
        response, declined = await self._preview_legacy(request, trace, deadline)
        return response, declined or graph.declined

    async def _preview_mixed_catalog(
        self,
        request: InvokeRequest,
        definitions: list[MetricDefinition],
        trace: TraceCollector,
        deadline: Deadline | None,
    ) -> tuple[InvokeResponse | None, DeclinedMetricContext | None]:
        exact = self._metric_resolver.exact_name_synonym_match(
            request.query, request.namespace, lambda d: _grant_permits(request.profile, d)
        )
        if exact.found and not exact.residual and not self._metric_resolver.is_fragment(exact.metric_id):
            return await self._preview_legacy(request, trace, deadline, exact)
        language = lexicon.language_for_tag(current_label_preference().preferred_tag)
        examples = lexicon.member_examples(request.query, language)
        if not request.options.get("dimensions"):
            core = _CoreDeclines()
            response, context = await self._preview_sql_fragments(request, definitions, trace, deadline, core)
            if response or context or not core.open:
                return response, context
        if examples or exact.match_count > 1:
            return None, None
        # Only a complete fuzzy legacy phrase can follow a fragment miss. A partial match
        # would drop a cold or unknown fragment value even when Tier 1 is explicitly pinned.
        if not request.options.get("dimensions"):
            match = self._metric_resolver.fuzzy_match(
                request.query, request.namespace, lambda d: _grant_permits(request.profile, d), compose_fragments=True
            )
            if not match.found or match.residual or self._metric_resolver.is_fragment(match.metric_id):
                return None, None
            return await self._preview_legacy(request, trace, deadline, match)
        return await self._preview_legacy(request, trace, deadline)

    async def _preview_legacy(
        self, request: InvokeRequest, trace: TraceCollector, deadline: Deadline | None, match: MetricMatch | None = None
    ) -> tuple[InvokeResponse | None, DeclinedMetricContext | None]:
        return await self._run_tier1_metric(
            request.query,
            request.namespace,
            request.profile,
            request.options,
            trace,
            request.options.get("modelId"),
            deadline,
            matched=match,
        )

    async def _preview_sql_fragments(
        self,
        request: InvokeRequest,
        definitions: list[MetricDefinition],
        trace: TraceCollector,
        deadline: Deadline | None,
        core: _CoreDeclines,
    ) -> tuple[InvokeResponse | None, DeclinedMetricContext | None]:
        """Compose against preview-safe values and retain any decline for Tier 2."""
        resolved, context = await self._resolve_single_fragment(
            request.query,
            request.namespace,
            definitions,
            request.profile,
            trace,
            matcher=self._fragment_matcher,
            label=_matcher_name(self._fragment_matcher),
            core=core,
            preview=True,
        )
        if resolved is None:
            return None, context
        resolution, _ = resolved
        if request.profile.get("allowedMetrics") is not None and not resolution.touched:
            core.close("no authorised metric in the fragment resolution")
            return None, None
        for definition in resolution.touched:
            self._enforce_allowed_metrics(
                MetricMatch(found=True, metric_id=definition.metric_id, metric_name=definition.name),
                request.profile,
                request.namespace,
                trace,
                0,
            )
        core.close("a fragment matched")
        match = MetricMatch(found=True, match_source="fragment", data_source_id=resolution.data_source_id)
        trace.record(StepId.T1_METRIC_MATCH, "success", 0, detail={"matchSource": "fragment"})
        response = await self._execute_metric_sql(
            match,
            _fragment_preview_sql(resolution, request.options),
            request.profile,
            request.namespace,
            request.options,
            trace,
            request.options.get("modelId"),
            deadline,
        )
        return response, None

    async def _run_tier2(
        self,
        query: str,
        namespace: str,
        profile: dict,
        options: dict,
        trace: TraceCollector,
        *,
        embedding: list[float] | None = None,
        strategy_selection: StrategyOption,
        tier_override: int | None,
        model_id: str | None = None,
        deadline: Deadline | None = None,
        declined_metric: DeclinedMetricContext | None = None,
        has_unstructured_source: bool = True,
        structured_backends: frozenset[StructuredBackend] | None = None,
        surface_drop: bool = False,
    ) -> tuple[InvokeResponse | None, str | None]:
        """Run Tier 2 strategies and return (response, sparql_for_tier3_grounding).

        Called only when a strategy applies, so ``strategy_selection`` is always a
        real StrategyOption (never a skip sentinel).

        ``declined_metric`` carries the governed definition Tier-1 matched but
        declined, so the SQL writer extends the authored formula rather than
        composing a replacement for it.

        A result below the confidence threshold (``TIER2_CONFIDENCE_FLOOR``) is
        dropped unless Tier 2 is pinned: the drop is logged and traced, and with
        ``surface_drop`` (the cascade and the routed structured runner) it is also
        kept for the enclosing ``resolve()`` call to report to the caller.
        """
        floor = self._tier2_confidence_floor
        context = StrategyContext(
            embedding=embedding,
            profile=profile,
            options=options,
            trace=trace,
            model_id=model_id,
            deadline=deadline,
            declined_metric=declined_metric,
            schema_visible=self._resolve_include_sql(options, namespace, profile)
            or self._resolve_include_sparql(options, namespace, profile),
            confidence_floor=floor,
        )

        result = await self._structured_query_tier.resolve(
            query,
            namespace,
            context,
            option=strategy_selection,
            tier3_follows=self._should_run_tier3(tier_override),
            structured_backends=structured_backends,
        )
        chain_returned_none = result is None
        field_fallthrough = False
        gate_drop = False

        if result is not None:
            max_rows = capped_max_rows(options)
            if len(result.rows) > max_rows:
                result = replace(result, rows=result.rows[:max_rows], row_count=max_rows, truncated=True)

            # Confidence gate: unless the caller pinned Tier 2, a result below the
            # floor falls through to Tier 3 even when it returned rows.
            # A NOT_ANSWERABLE_RANGE row is final whatever the confidence: the tables
            # are the authority. A NOT_ANSWERABLE_FIELD row is final only when the
            # namespace has no unstructured source; otherwise a document may hold the
            # answer, so it falls through to Tier 3.
            refusal_kind = not_answerable_kind(result)
            field_to_tier3 = refusal_kind == NOT_ANSWERABLE_FIELD and has_unstructured_source
            keep_refusal = refusal_kind is not None and not field_to_tier3
            low_confidence = result.confidence < floor
            if keep_refusal:
                # The structured data reported it cannot answer: a period the tables do not
                # cover (RANGE), or — with no unstructured source to fall through to — a
                # measure no column holds (FIELD). Return it as a refusal, not as data: the
                # writer's reason as plain synthesized text (sentinel prefix stripped), no
                # fake result row, zero confidence. The writer's own (often high) confidence
                # never surfaces, and the raw NOT_ANSWERABLE_ sentinel never reaches the user.
                logger.info(
                    "tier2_not_answerable_final",
                    kind=refusal_kind,
                    tier2_confidence=result.confidence,
                    strategy=result.strategy_name,
                    namespace=namespace,
                )
                response = InvokeResponse(
                    result=self._assembler.assemble_tier2_not_answerable(
                        reason=redact_refusal_reason(
                            not_answerable_reason(result),
                            namespace=namespace,
                            sql=result.sql,
                            tables=[*result.retrieved_tables, *result.expanded_tables],
                        ),
                        trace=trace,
                        namespace=namespace,
                        kind=refusal_kind,
                        principal=display_principal(profile),
                        strategy=result.strategy_name,
                        model_id=model_id,
                        ontology_version=result.ontology_version or None,
                    )
                )
                return response, None
            # A FIELD fall-through is never a gate drop, even at low confidence.
            field_fallthrough = tier_override != 2 and field_to_tier3
            gate_drop = low_confidence and not field_to_tier3 and tier_override != 2
            if field_fallthrough:
                logger.info(
                    "tier2_not_answerable_field_fallthrough",
                    tier2_confidence=result.confidence,
                    row_count=result.row_count,
                    strategy=result.strategy_name,
                    namespace=namespace,
                )
                result = None
            elif gate_drop:
                logger.info(
                    "tier2_dropped_low_confidence",
                    strategy=result.strategy_name,
                    confidence=result.confidence,
                    threshold=floor,
                    row_count=result.row_count,
                    truncated=result.truncated,
                    namespace=namespace,
                )
                self._record_tier2_drop(result, trace, floor, surface=surface_drop)
                result = None

        if result is None:
            if tier_override == 2:
                # A pinned Tier-2 miss, including a low-confidence empty result, is
                # "no data found" (404), not a server fault.
                raise NoResultError("No result for the requested tier (tierOverride=2)", tier=2)
            if field_fallthrough:
                failure_reason = "tier2_not_answerable_field"
            elif gate_drop:
                failure_reason = "tier2_low_confidence"
            elif chain_returned_none and context.low_confidence_rejections > 0:
                failure_reason = "tier2_rejected_low_confidence"
            else:
                failure_reason = "all_strategies_failed"
            logger.info(
                "tier2_fallback_decision",
                query_length=len(query),
                namespace=namespace,
                failure_reason=failure_reason,
            )
            return None, None

        logger.info(
            "tier2_accepted",
            query_length=len(query),
            tier2_confidence=result.confidence,
            namespace=namespace,
            strategy=result.strategy_name,
        )

        # Runtime SHACL validation of Tier-2 result rows — covers BOTH the
        # Ontop and NL→SQL assembly branches since both read rows/columns off the
        # same StrategyResult. Awaited here so the CPU-bound
        # pyshacl call is offloaded off the event loop; recorded as a shacl_validate
        # step. Per-request blocking may then withhold flagged rows.
        blocking = self._resolve_blocking(options, self._shacl_blocking)
        shacl_outcome = await self._run_shacl_validation(
            rows=result.rows,
            columns=result.columns,
            namespace=namespace,
            ontology_version=None,
            trace=trace,
            explain=self._resolve_explain(options),
            deadline=deadline,
            sql=getattr(result, "sql", None),
        )
        withheld_count = 0
        if blocking:
            kept_rows = self._apply_shacl_blocking(
                result.rows,
                shacl_outcome,
                namespace=namespace,
                trace=trace,
            )
            if len(kept_rows) != len(result.rows):
                withheld_count = len(result.rows) - len(kept_rows)
                result = replace(result, rows=kept_rows, row_count=len(kept_rows))

        response = self._strategy_result_to_response(
            result,
            trace,
            namespace,
            profile,
            model_id=model_id,
            include_sql=self._resolve_include_sql(options, namespace, profile),
            include_sparql=self._resolve_include_sparql(options, namespace, profile),
            withheld_count=withheld_count,
        )
        return response, result.sparql or None

    @staticmethod
    def _record_tier2_drop(result: StrategyResult, trace: TraceCollector, floor: float, *, surface: bool) -> None:
        """Trace a gate drop and keep it on the enclosing ``resolve()`` call's scope.

        The step's message is completed with what produced the answer when that call
        returns (see :meth:`resolve`). Outside a ``resolve()`` call only the step is recorded.
        """
        message = (
            f"Tier 2 ({strategy_label(result.strategy_name)}) found {format_rows(result.row_count)}, "
            f"but its confidence ({format_confidence(result.confidence)}) is below the "
            f"{format_confidence(floor)} threshold, so they were not used."
        )
        step = trace.record(
            StepId.T2_DROPPED,
            "skipped",
            0,
            detail={
                "strategy": result.strategy_name,
                "confidence": result.confidence,
                "threshold": floor,
                "rowCount": result.row_count,
                "truncated": result.truncated,
            },
            message=message,
        )
        scope = _DROP_SCOPE.get()
        if scope is None:
            return
        scope.pending.append((step, message))
        if surface:
            scope.surfaced.append(
                Tier2Drop(
                    strategy=result.strategy_name,
                    confidence=result.confidence,
                    threshold=floor,
                    row_count=result.row_count,
                    truncated=result.truncated,
                    sql=result.sql or None,
                    sparql=result.sparql or None,
                )
            )

    def _strategy_result_to_response(
        self,
        result: StrategyResult,
        trace: TraceCollector,
        namespace: str,
        profile: dict,
        model_id: str | None = None,
        include_sql: bool = False,
        include_sparql: bool = False,
        withheld_count: int = 0,
    ) -> InvokeResponse:
        """Convert a StrategyResult into the appropriate InvokeResponse.

        Note: SHACL validation runs in the async caller (``_run_tier2``)
        BEFORE this assembly, so the CPU-bound pyshacl call can be offloaded off
        the event loop; this method stays synchronous (assembly only).

        ``withheld_count`` is the number of rows removed by strict-mode SHACL
        blocking; it lets the Tier-2 calibrator distinguish a policy suppression
        (rows found, then withheld) from an executed-empty result.
        """
        # A native SPARQL answer is shaped like an Ontop one (SPARQL, no SQL leg), but
        # it names the graph source it ran against — Ontop's VKG spans its mappings.
        native_sparql = result.strategy_name == StrategyOption.NL_TO_SPARQL
        if result.ontop_assembly or native_sparql:
            response = InvokeResponse(
                result=self._assembler.assemble_tier2(
                    rows=result.rows,
                    columns=result.columns,
                    sql_used=result.sql or None,
                    sparql=result.sparql,
                    confidence=result.confidence,
                    # Only the executing VKG's translate response knows the snapshot
                    # version this query used; other paths report null.
                    ontology_version=result.ontology_version or None,
                    data_sources=[result.data_source_id] if native_sparql and result.data_source_id else None,
                    trace=trace,
                    namespace=namespace,
                    principal=display_principal(profile),
                    row_count=result.row_count,
                    truncated=result.truncated,
                    strategy=result.strategy_name,
                    model_id=model_id,
                    include_sql=include_sql,
                    include_sparql=include_sparql,
                    withheld_count=withheld_count,
                    name_findings=result.name_findings,
                    empty_answer=result.empty_answer,
                    names_unchecked=result.names_unchecked,
                )
            )
        else:
            response = InvokeResponse(
                result=self._assembler.assemble_nl_to_sql(
                    rows=result.rows,
                    columns=result.columns,
                    sql_used=result.sql,
                    confidence=result.confidence,
                    # Response metadata reaches the caller: list only the tables
                    # the grant's ``tableAllowlist`` permits (the trace steps are
                    # filtered the same way where they are recorded).
                    retrieved_tables=tables_visible_to(result.retrieved_tables, profile),
                    expanded_tables=tables_visible_to(result.expanded_tables, profile),
                    trace=trace,
                    namespace=namespace,
                    principal=display_principal(profile),
                    strategy=result.strategy_name,
                    model_id=model_id,
                    include_sql=include_sql,
                )
            )

        return response

    async def _run_tier1(
        self,
        query: str,
        namespace: str,
        profile: dict,
        options: dict,
        trace: TraceCollector,
        model_id: str | None = None,
        deadline: Deadline | None = None,
        core: _CoreDeclines | None = None,
    ) -> tuple[InvokeResponse | None, DeclinedMetricContext | None]:
        """Run Tier 1's SQL steps and return ``(response, declined_metric_context)``.

        The second element is populated ONLY when the residual-qualifier gate
        declined an otherwise-good match. It carries the authored formula onward so
        Tier 2 extends the governed definition instead of reinventing it; every
        other outcome — a clean hit, a miss, a multi-metric bypass, an execution
        failure — returns ``None`` for it.
        """
        # Fragment (composed-metric) path first: the matcher + composer answer multi-condition
        # questions ("fans interested in jazz") from the namespace's parameterized metrics.
        # When it declines, the legacy single-metric match below runs exactly as before; the
        # fragment metrics it recognised go on to Tier 2 as context unless the legacy path
        # forwards its own declined metric.
        core = core if core is not None else _CoreDeclines()
        fragment_response, fragment_context = await self._run_tier1_fragment(
            query, namespace, profile, options, trace, model_id, deadline, core=core
        )
        if fragment_response is not None:
            return fragment_response, None
        language = lexicon.language_for_tag(current_label_preference().preferred_tag)
        if lexicon.member_examples(query, language):
            # Only a deterministic member projection can satisfy a spoken page size.
            return None, fragment_context
        # A full refresh can still be within its TTL when a new fragment is published. The legacy
        # on-miss lookup below may discover it after composition has already tried the old snapshot.
        # Retry composition only when that lookup changed the caller's readable fragment definitions.
        fragments_before = (
            tuple(d for d in self._metric_resolver.fragment_definitions(namespace) if _grant_permits(profile, d))
            if self._value_provider is not None and self._query_executor
            else None
        )
        response, declined = await self._run_tier1_metric(
            query, namespace, profile, options, trace, model_id, deadline, core=core
        )
        if response is None and fragments_before is not None:
            fragments_after = tuple(
                d for d in self._metric_resolver.fragment_definitions(namespace) if _grant_permits(profile, d)
            )
            if fragments_after != fragments_before:
                refreshed_response, refreshed_context = await self._run_tier1_fragment(
                    query,
                    namespace,
                    profile,
                    options,
                    trace,
                    model_id,
                    deadline,
                    core=core,
                )
                if refreshed_response is not None:
                    return refreshed_response, None
                fragment_context = refreshed_context or fragment_context
        if declined is not None and not declined.prompt_block and fragment_context is not None:
            # A legacy hit with no governed block to forward must not replace the fragment's.
            declined = fragment_context
        if response is None and declined is None:
            if core.open and self._llm_fallback is not None:
                fallback_response, fallback_context = await self._run_tier1_fragment(
                    query, namespace, profile, options, trace, model_id, deadline, fallback=True
                )
                if fallback_response is not None:
                    return fallback_response, None
                # What the model recognised before declining goes to Tier 2, as its trace step says.
                return None, fragment_context or fallback_context
            return None, fragment_context
        return response, declined

    async def _readable_match(self, query: str, namespace: str, profile: dict) -> MetricMatch:
        """The legacy metric match over what the caller's grant permits only.

        A metric the grant denies is no candidate: it neither matches, counts nor decides the route, so a question
        naming it, by its name, a synonym or a misspelling, reads as one naming a missing metric.
        """
        compose_fragments = self._value_provider is not None
        if profile.get("allowedMetrics") is None:
            return await self._metric_resolver.match(query, namespace, compose_fragments=compose_fragments)
        return await self._metric_resolver.match(
            query,
            namespace,
            lambda d: _metric_allowed(profile, d.metric_id, d.name),
            compose_fragments=compose_fragments,
        )

    async def _run_tier1_metric(
        self,
        query: str,
        namespace: str,
        profile: dict,
        options: dict,
        trace: TraceCollector,
        model_id: str | None,
        deadline: Deadline | None,
        core: _CoreDeclines | None = None,
        *,
        matched: MetricMatch | None = None,
        sparql_only: bool = False,
    ) -> tuple[InvokeResponse | None, DeclinedMetricContext | None]:
        """The legacy single-metric match: ``(response, declined_metric_context)`` as in ``_run_tier1``.

        ``sparql_only`` (a graph-only namespace) matches SPARQL metrics alone, and a miss records nothing.
        """
        if sparql_only and self._metric_resolver.known_without_sparql_metrics(namespace) is True:
            return None, None  # nothing to match, and nothing a match would read: skip it (no Neptune wait)
        t1_start = time.perf_counter()
        if sparql_only:
            metric_match = await self._metric_resolver.match(
                query,
                namespace,
                lambda d: _metric_allowed(profile, d.metric_id, d.name) and d.query_language == QUERY_LANGUAGE_SPARQL,
            )
        else:
            metric_match = matched or await self._readable_match(query, namespace, profile)
        t1_ms = int((time.perf_counter() - t1_start) * 1000)
        if sparql_only and not (metric_match.found and metric_match.query_language == QUERY_LANGUAGE_SPARQL):
            return None, None
        if metric_match.found and core is not None:
            core.close("a governed metric matched")

        # A query referencing more than one governed metric is ambiguous for the
        # single-metric Tier-1 path, so bypass Tier 1. Checked before .found so we
        # never execute just the first of several.
        if metric_match.match_count > 1:
            trace.record(
                StepId.T1_METRIC_MATCH,
                "multi_metric_bypass",
                t1_ms,
                detail=f"{metric_match.match_count} metrics",
            )
            return None, None

        # Authorize before the residual-qualifier gate; see _enforce_allowed_metrics.
        if metric_match.found:
            self._enforce_allowed_metrics(metric_match, profile, namespace, trace, t1_ms)

        # A partial match bypasses to Tier 2 (see _unhandled_qualifier); checked
        # before .found's success trace so a declined question never records a hit.
        unhandled = self._unhandled_qualifier(metric_match, options) if metric_match.found else ""
        if unhandled:
            declined = DeclinedMetricContext.from_match(metric_match, unhandled)
            trace.record(
                StepId.T1_METRIC_MATCH,
                "residual_qualifier_bypass",
                t1_ms,
                detail={
                    "metricName": metric_match.metric_name,
                    "matchSource": metric_match.match_source,
                    # The span of the question Tier-1 could not honour.
                    "unhandledQualifier": unhandled,
                    # The span that did match.
                    "matchedText": metric_match.matched_text,
                    # Whether the authored formula was forwarded to Tier 2; False
                    # exactly when ``prompt_block`` is empty.
                    "governedDefinitionForwarded": bool(declined.prompt_block),
                },
            )
            logger.info(
                "tier1_residual_qualifier_bypass",
                namespace=namespace,
                metric=metric_match.metric_name,
                match_source=metric_match.match_source,
                matched_text=metric_match.matched_text,
                unhandled=unhandled,
                governed_definition_forwarded=bool(declined.prompt_block),
            )
            return None, declined

        if metric_match.found:
            trace.record(
                StepId.T1_METRIC_MATCH,
                "success",
                t1_ms,
                detail={
                    "metricName": metric_match.metric_name,
                    "matchSource": metric_match.match_source,
                    "confidence": metric_match.match_confidence,
                },
            )

            if metric_match.query_language == QUERY_LANGUAGE_SPARQL:
                response = await self._execute_metric_sparql(
                    metric_match, profile, namespace, options, trace, model_id, deadline
                )
                return response, None

            if not metric_match.sql_template or (not self._query_executor and not is_preview(options)):
                trace.record(StepId.T1_EXECUTE, "skipped", 0, detail="no executor or sql_template")
                return None, None

            # substitute caller-supplied dimension values into the metric
            # SQL template via parameterized (sqlglot-literal) binding — NOT string
            # interpolation. Done BEFORE the firewall so authz applies to the FINAL
            # executed SQL. A substitution error (unknown/missing/undeclared
            # dimension) fails closed → bypass Tier-1 to Tier-2/3 rather than run a
            # half-bound template.
            metric_sql = metric_match.sql_template
            dimensions = options.get("dimensions") or {}
            # Defense in depth: the wire shape (a LIST of DimensionFilter objects)
            # is converted to this name->value mapping by
            # ``InvokeRequest._normalize_dimensions``, which is the only supported
            # entry point. Anything else here means an unvalidated internal caller;
            # fail CLOSED to Tier-2/3 rather than let substitute_dimensions raise
            # AttributeError on .items() and surface as a blanket 500.
            if not isinstance(dimensions, dict):
                trace.record(
                    StepId.T1_METRIC_MATCH,
                    "dimension_substitution_failed",
                    t1_ms,
                    detail=f"dimensions must be a mapping, got {type(dimensions).__name__}",
                )
                logger.warning("tier1_dimensions_malformed", dimensions_type=type(dimensions).__name__)
                return None, None
            if dimensions or "{" in metric_sql or ":" in metric_sql:
                try:
                    metric_sql = MetricResolver.substitute_dimensions(
                        metric_match.sql_template, dimensions, metric_match.dimensions
                    )
                except ValueError as e:
                    # Trace detail carries exception type only — raw str(e) can
                    # leak SQL fragments / dimension values (potential PII).
                    # Server-side logging (below) still captures the full
                    # exception for operators.
                    trace.record(
                        StepId.T1_METRIC_MATCH,
                        "dimension_substitution_failed",
                        t1_ms,
                        detail={"error": type(e).__name__},
                    )
                    logger.info("tier1_dimension_substitution_failed", error=str(e))
                    return None, None

            # Log the pre-substitution template (placeholders, not values) to
            # avoid leaking caller-supplied dimension values (potential PII) into
            # logs.
            logger.debug("t1_sql_template", sql=metric_match.sql_template)
            response = await self._execute_metric_sql(
                metric_match, metric_sql, profile, namespace, options, trace, model_id, deadline
            )
            return response, None

        trace.record(StepId.T1_METRIC_MATCH, "miss", t1_ms, detail={"query_length": len(query)})
        return None, None

    async def _run_tier1_fragment(
        self,
        query: str,
        namespace: str,
        profile: dict,
        options: dict,
        trace: TraceCollector,
        model_id: str | None,
        deadline: Deadline | None,
        *,
        fallback: bool = False,
        core: _CoreDeclines | None = None,
    ) -> tuple[InvokeResponse | None, DeclinedMetricContext | None]:
        """Answer via the fragment matcher + composer, or fall through: ``(response, context)``.

        The deterministic matcher by default; the cascade's LLM matcher with ``fallback``, once every
        deterministic stage has declined (``_run_tier1``). ``core`` records, for the deterministic run,
        whether the LLM fallback may try the question.

        On a decline, ``context`` carries the governed fragment metrics the matcher recognised
        (only those the principal's ``allowedMetrics`` grant permits) for Tier 2 — never an answer.

        Authorization: every governed metric the composed query uses must pass the
        principal's ``allowedMetrics`` grant (fail-closed — a denied one raises, as on the
        legacy path). A restrictive grant on a question that touches NO governed metric
        (member-attribute filters only) falls through rather than answering without a
        metric to authorize. The composed SQL then runs through the same firewall +
        executor as a legacy metric.
        """
        if self._value_provider is None or not self._query_executor:
            return None, None
        await self._metric_resolver.ensure_namespace_loaded(namespace)
        # All member-space names establish the requested entity. _resolve_fragment_groups filters
        # each group by grant before its value lookup and matcher see the definitions.
        definitions = self._metric_resolver.fragment_definitions(namespace)
        if not any(_grant_permits(profile, d) for d in definitions):
            return None, None
        if options.get("dimensions"):
            # A composed query has no slot for caller dimensions; the legacy path and Tier 2 bind them.
            trace.record(StepId.T1_METRIC_MATCH, "fragment_skipped_caller_dimensions", 0)
            return None, None
        # An exact governed-metric name/synonym match is the business's own phrasing for a
        # legacy metric — it wins over composing an answer from fragments.
        exact = self._metric_resolver.exact_name_synonym_match(
            query, namespace, lambda d: _metric_allowed(profile, d.metric_id, d.name)
        )
        if exact.found and not self._metric_resolver.is_fragment(exact.metric_id):
            return None, None
        matcher = self._llm_fallback if fallback and self._llm_fallback is not None else self._fragment_matcher
        label = _matcher_name(matcher)
        resolved, context = await self._resolve_single_fragment(
            query, namespace, definitions, profile, trace, matcher=matcher, label=label, core=core
        )
        if resolved is None:
            return None, context
        resolution, t_ms = resolved
        if core is not None:
            core.close("the fragment matcher shaped the question")
        if profile.get("allowedMetrics") is not None and not resolution.touched:
            trace.record(StepId.T1_METRIC_MATCH, "fragment_no_governed_metric", t_ms)
            return None, None
        for d in resolution.touched:
            self._enforce_allowed_metrics(
                MetricMatch(found=True, metric_id=d.metric_id, metric_name=d.name), profile, namespace, trace, t_ms
            )
        name = "+".join(d.name for d in resolution.touched) or "member_space"
        trace.record(
            StepId.T1_METRIC_MATCH,
            "success",
            t_ms,
            detail={
                "metricName": name,
                "matchSource": "fragment",
                "matcher": resolution.matched_by or label,
                "stage": _stage(resolution.matched_by or label),
                "conditions": list(resolution.metric_names),
                **({"valueIndexCapped": list(resolution.capped)} if resolution.capped else {}),
            },
        )
        synthetic = MetricMatch(
            found=True,
            metric_id=name,
            metric_name=name,
            sql_template=resolution.sql,
            data_source_id=resolution.data_source_id,
            match_source="fragment",
            match_count=1,
        )
        # Same contract as a legacy metric: an execution failure (a timeout included) is a
        # terminal DataSourceUnavailableError, a policy denial is terminal, and a deadline
        # under one second skips the query and falls through.
        shaped_by = resolution.matched_by or label
        exec_start = time.perf_counter()
        response = await self._execute_metric_sql(
            synthetic,
            resolution.sql,
            profile,
            namespace,
            options,
            trace,
            model_id,
            deadline,
            example_limit=_example_limit(resolution.examples, options),
            matched_by=shaped_by,
            stage=_stage(shaped_by),
        )
        if response is None:
            # Say so in the trace: the match step above recorded "success", and without this the
            # answer from a lower tier would read as if Tier 1 had produced it.
            trace.record(
                StepId.T1_METRIC_MATCH,
                "fragment_not_executed",
                int((time.perf_counter() - exec_start) * 1000),
                detail={"fallthrough": True},
            )
        return response, None

    async def _resolve_single_fragment(
        self,
        query: str,
        namespace: str,
        definitions: list,
        profile: dict,
        trace: TraceCollector,
        *,
        matcher: Matcher,
        label: str,
        core: _CoreDeclines | None = None,
        preview: bool = False,
    ) -> tuple[tuple[fragment_serve.FragmentResolution, int] | None, DeclinedMetricContext | None]:
        """The one resolution that shapes the question with its elapsed ms, or None to fall through.

        Bounded by the fragment budget; a timeout, a resolver error, no resolution, or
        several (an ambiguous member space / source) all decline. When nothing shaped it, the
        second item is the decline context for Tier 2 (see ``_run_tier1_fragment``). Several
        resolutions, or a final decline, close ``core``: the LLM fallback may then not try the question.
        """
        t_start = time.perf_counter()
        try:
            outcomes = await asyncio.wait_for(
                self._resolve_fragment_groups(query, namespace, definitions, profile, matcher, preview=preview),
                timeout=_FRAGMENT_RESOLVE_BUDGET_S,
            )
        except TimeoutError:
            if core is not None and preview:
                core.close("fragment timeout")
            logger.info("tier1_fragment_budget_exhausted", namespace=namespace)
            trace.record(StepId.T1_METRIC_MATCH, "fragment_timeout", int((time.perf_counter() - t_start) * 1000))
            return None, None
        except Exception as e:  # service boundary: a fragment-path bug must not break Tier-1
            if core is not None and preview:
                core.close("fragment error")
                trace.record(StepId.T1_METRIC_MATCH, "fragment_error", int((time.perf_counter() - t_start) * 1000))
            logger.warning("tier1_fragment_resolve_error", namespace=namespace, error=type(e).__name__)
            return None, None
        t_ms = int((time.perf_counter() - t_start) * 1000)
        resolutions = [o for o in outcomes if isinstance(o, fragment_serve.FragmentResolution)]
        if len(resolutions) != 1:
            # None shaped it → decline. Several member spaces / sources shaped it → which
            # table the question is about is ambiguous; decline rather than pick one.
            context = None
            explained: dict = {}
            if not resolutions:
                declines = [o for o in outcomes if isinstance(o, fragment_serve.FragmentDecline)]
                context = _fragment_decline_context(declines, profile)
                explained = _fragment_decline_detail(declines, definitions, profile)
                final = next((d.reason for d in declines if d.final), None)
                if final is not None and core is not None:
                    core.close(f"a final decline: {final}")
            elif core is not None:
                core.close("several member spaces or sources shaped the question")
            detail = {
                "governedDefinitionForwarded": bool(context and context.prompt_block),
                "matcher": label,
                **explained,
            }
            trace.record(
                StepId.T1_METRIC_MATCH,
                "fragment_declined" if not resolutions else "fragment_ambiguous",
                t_ms,
                detail=detail,
            )
            return None, context
        (resolution,) = resolutions
        return (resolution, t_ms), None

    async def _resolve_fragment_groups(
        self, query: str, namespace: str, definitions: list, profile: dict, matcher: Matcher, *, preview: bool = False
    ) -> list[fragment_serve.FragmentResolution | fragment_serve.FragmentDecline]:
        """Shape the question against each (member space, data source) group of fragments."""
        # Read the question in the namespace's own language (bound per request by main).
        language = lexicon.language_for_tag(current_label_preference().preferred_tag)
        if not lexicon.available(language):
            # No lexicon reads the question, so skip the path and its value index, which would be rebuilt every time.
            logger.info("tier1_fragment_language_unsupported", namespace=namespace, language=language)
            return []

        provider = self._value_provider
        if provider is None:  # the caller checks this; narrowed here for the closure
            return []

        async def one(group: list) -> fragment_serve.FragmentResolution | fragment_serve.FragmentDecline | None:
            group = [d for d in group if _grant_permits(profile, d)]
            if not group:
                return None
            resolve_values = provider.preview_resolver_for if preview else provider.resolver_for
            resolver = await resolve_values(namespace, group, profile, language)
            if resolver is None:
                return None
            return await fragment_serve.resolve_or_decline(query, group, resolver, language, matcher=matcher)

        # Groups are independent (own member space, own source), and a matcher mode may spend
        # seconds per call (LLM): resolve them concurrently so the budget covers one, not N.
        with lexicon.using(language):
            groups = fragment_serve.group_definitions(definitions, query)
        results = await asyncio.gather(*(one(g) for g in groups))
        return [r for r in results if r is not None]

    def _metric_timeout_s(self, deadline: Deadline | None) -> int | None:
        """The Tier-1 statement timeout within the request deadline; None when less than a second is left."""
        remaining_s = deadline.remaining_s() if deadline is not None else None
        if remaining_s is not None and remaining_s < 1:
            return None
        if remaining_s is None:
            return self._tier1_metric_timeout_s
        return min(self._tier1_metric_timeout_s, max(1, int(remaining_s)))

    async def _execute_metric_sparql(
        self,
        metric_match: MetricMatch,
        profile: dict,
        namespace: str,
        options: dict,
        trace: TraceCollector,
        model_id: str | None,
        deadline: Deadline | None,
    ) -> InvokeResponse | None:
        """Run a SPARQL metric's query on its graph source and assemble the Tier-1 answer, as the SQL path does.

        The query runs as written through the SPARQL firewall Tier 2 uses (``SparqlStrategy.run_metric_query``).
        A SPARQL metric takes no dimensions: a request that sends some is declined rather than answered with the
        unfiltered value. Without a runner, a source, a firewall pass or an answer, the step is
        traced and Tier 1 falls through: never a guessed answer. A Cedar deny raises, as on the SQL path.
        """
        language = {"queryLanguage": QUERY_LANGUAGE_SPARQL}
        if options.get("dimensions"):
            trace.record(
                StepId.T1_EXECUTE,
                "skipped",
                0,
                detail={**language, "reason": "a SPARQL metric takes no dimensions"},
                tool_used="sparql-engine",
            )
            return None
        if self._sparql_metric_runner is None or not metric_match.sparql_query.strip():
            reason = "graph sources are not enabled" if self._sparql_metric_runner is None else "empty SPARQL query"
            trace.record(
                StepId.T1_EXECUTE, "skipped", 0, detail={**language, "reason": reason}, tool_used="sparql-engine"
            )
            return None
        timeout_seconds = self._metric_timeout_s(deadline)
        if timeout_seconds is None:
            trace.record(
                StepId.T1_EXECUTE,
                "skipped",
                0,
                detail={**language, "reason": "request deadline exhausted"},
                tool_used="sparql-engine",
            )
            return None

        logger.debug("t1_sparql_query", sparql=metric_match.sparql_query[:2000])
        principal_label = display_principal(profile) or "unknown"
        start = time.perf_counter()
        try:
            outcome = await self._sparql_metric_runner.run_metric_query(
                metric_match.sparql_query,
                namespace,
                metric_match.data_source_id,
                profile=profile,
                timeout_s=timeout_seconds,
            )
        except AccessDeniedError as e:
            trace.record(
                StepId.T1_AUTHORIZE,
                "denied",
                int((time.perf_counter() - start) * 1000),
                detail={"principal": principal_label, "decision": "deny", "reason": str(e)},
                tool_used="cedar",
            )
            raise
        # Cedar admitted the principal to the namespace (the runner raises otherwise), as on the SQL path.
        allow = {"principal": principal_label, "decision": "allow"}
        trace.record(StepId.T1_AUTHORIZE, "allow", 0, detail=allow, tool_used="cedar")
        if isinstance(outcome, MetricSparqlRefusal):
            step = StepId.T1_FIREWALL if outcome.step == "firewall" else StepId.T1_EXECUTE
            tool = "sparql-firewall" if outcome.step == "firewall" else "sparql-engine"
            trace.record(
                step, "error", outcome.elapsed_ms, detail={**language, "reason": outcome.reason, **outcome.detail},
                tool_used=tool,
            )  # fmt: skip
            logger.info(
                "tier1_sparql_metric_not_answered",
                namespace=namespace,
                metric=metric_match.metric_name,
                step=outcome.step,
                reason=outcome.reason,
            )
            return None

        trace.record(
            StepId.T1_FIREWALL,
            "success",
            outcome.firewall_ms,
            detail={**language, "decision": "authorized"},
            tool_used="sparql-firewall",
        )
        if outcome.truncated:
            # The firewall's result cap bounded the read: what came back is a first page, never the answer.
            trace.record(
                StepId.T1_EXECUTE,
                "error",
                outcome.execute_ms,
                detail={**language, "reason": "row_limit", "rowCount": len(outcome.rows)},
                tool_used="sparql-engine",
            )
            logger.info(
                "tier1_sparql_metric_not_answered",
                namespace=namespace,
                metric=metric_match.metric_name,
                step="execute",
                reason="row_limit",
            )
            return None
        trace.record(
            StepId.T1_EXECUTE,
            "success",
            outcome.execute_ms,
            detail={
                **language,
                "rowCount": len(outcome.rows),
                "dataSourceId": outcome.data_source_id,
                "timeoutSeconds": timeout_seconds,
                "engine": outcome.engine or "unknown",
            },
            tool_used="sparql-engine",
        )
        columns = metric_match.columns or outcome.columns
        return InvokeResponse(
            result=self._assembler.assemble_tier1(
                rows=outcome.rows,
                columns=columns,
                metric_name=metric_match.metric_name,
                sql_used=metric_match.sparql_query,
                trace=trace,
                namespace=namespace,
                principal=display_principal(profile),
                # A fuzzy near miss reports its similarity (<1.0), as on the SQL path.
                match_confidence=metric_match.match_confidence,
                match_source=metric_match.match_source,
                model_id=model_id,
                query_language=QUERY_LANGUAGE_SPARQL,
                include_sparql=self._resolve_include_sparql(options, namespace, profile),
            )
        )

    def _metric_execution_timeout(
        self,
        deadline: Deadline | None,
        namespace: str,
        trace: TraceCollector,
    ) -> int | None:
        """Bound one metric query to the request budget, or record why it cannot start."""
        remaining_s = deadline.remaining_s() if deadline is not None else None
        if remaining_s is not None and remaining_s < 1:
            trace.record(
                StepId.T1_EXECUTE,
                "skipped",
                0,
                detail={
                    "reason": "request deadline exhausted",
                    "remainingSeconds": round(remaining_s, 3),
                },
                tool_used="sql-engine",
            )
            logger.info(
                "tier1_execute_skipped_deadline",
                namespace=namespace,
                remaining_seconds=round(remaining_s, 3),
            )
            return None
        if remaining_s is None:
            return self._tier1_metric_timeout_s
        # All concrete executors require a positive integer. The <1s branch
        # above skips execution, and max(1, ...) keeps that invariant explicit.
        return min(self._tier1_metric_timeout_s, max(1, int(remaining_s)))

    @staticmethod
    def _raise_metric_execution_failure(
        error: Exception,
        *,
        metric_match: MetricMatch,
        namespace: str,
        trace: TraceCollector,
        exec_start: float,
        timeout_seconds: int,
    ) -> None:
        """Record a masked execution failure and raise its stable public error."""
        exec_ms = int((time.perf_counter() - exec_start) * 1000)
        trace.record(
            StepId.T1_EXECUTE,
            "error",
            exec_ms,
            detail=client_error_detail(error, timeoutSeconds=timeout_seconds),
            tool_used="sql-engine",
        )
        logger.warning(
            "tier1_execute_failed",
            namespace=namespace,
            metric=metric_match.metric_name,
            error=type(error).__name__,
            detail=str(error)[:200],
            timeout_seconds=timeout_seconds,
        )
        # A cross-namespace SQL reference is a policy denial, not a data-source
        # outage. Detect the wrapped firewall cause while keeping generic
        # executor failures masked as DataSourceUnavailableError.
        if isinstance(error.__cause__, NamespaceSQLScopeError):
            raise NamespaceScopeDeniedError(
                "Access denied: SQL reference is outside the requested namespace"
            ) from error
        raise DataSourceUnavailableError(
            f"Metric '{metric_match.metric_name}' execution failed: {type(error).__name__}"
        ) from error

    async def _prepare_metric_execution_plan(
        self,
        metric_match: MetricMatch,
        authorized_sql: str,
        profile: dict,
        namespace: str,
        trace: TraceCollector,
        *,
        max_rows: int,
        timeout_seconds: int,
        exec_start: float,
    ) -> PreparedQueryPlan | None:
        """Prepare and finally authorize exact route bytes for the composite executor."""
        if not isinstance(self._query_executor, CompositeQueryExecutor):
            return None
        try:
            plan = await self._query_executor.prepare_metric_query(
                authorized_sql,
                namespace=namespace,
                data_source_id=metric_match.data_source_id,
                max_rows=max_rows,
            )
            final_result = self._firewall.evaluate(
                plan.sql,
                profile,
                namespace=namespace,
                dialect=plan.dialect,
            )
        except Exception as error:
            self._raise_metric_execution_failure(
                error,
                metric_match=metric_match,
                namespace=namespace,
                trace=trace,
                exec_start=exec_start,
                timeout_seconds=timeout_seconds,
            )
        if final_result.denied:
            logger.warning("tier1_final_firewall_denied", namespace=namespace, reason=final_result.reason)
            raise AccessDeniedError(final_result.reason)
        if final_result.authorized_sql != plan.sql:
            logger.warning("tier1_final_firewall_rewrite_refused", namespace=namespace)
            raise DataSourceUnavailableError(
                f"Metric '{metric_match.metric_name}' execution failed: final authorization changed sealed SQL"
            )
        return plan

    async def _run_metric_query(
        self,
        plan: PreparedQueryPlan | None,
        authorized_sql: str,
        metric_match: MetricMatch,
        *,
        namespace: str,
        max_rows: int,
        timeout_seconds: int,
        use_explicit_max_rows: bool,
    ) -> ClientQueryResult:
        """Execute a sealed composite plan or preserve the generic executor contract."""
        executor = self._query_executor
        if executor is None:
            raise RuntimeError("query executor is unavailable")
        if plan is not None:
            if not isinstance(executor, CompositeQueryExecutor):
                raise RuntimeError("sealed query plan requires the composite executor")
            return await executor.execute_metric_plan(
                plan,
                namespace=namespace,
                max_rows=max_rows,
                timeout_seconds=timeout_seconds,
            )
        if use_explicit_max_rows:
            return await executor.execute(
                authorized_sql,
                data_source_id=metric_match.data_source_id,
                namespace=namespace,
                timeout_seconds=timeout_seconds,
                max_rows=max_rows,
            )
        return await executor.execute(
            authorized_sql,
            data_source_id=metric_match.data_source_id,
            namespace=namespace,
            timeout_seconds=timeout_seconds,
        )

    async def _execute_metric_sql(
        self,
        metric_match: MetricMatch,
        metric_sql: str,
        profile: dict,
        namespace: str,
        options: dict,
        trace: TraceCollector,
        model_id: str | None,
        deadline: Deadline | None,
        *,
        example_limit: int | None = None,
        matched_by: str | None = None,
        stage: str | None = None,
    ) -> InvokeResponse | None:
        """Authorize (firewall + Cedar), execute, and assemble a Tier-1 metric answer.

        ``matched_by`` and ``stage``: which fragment matcher mode shaped the question (``spacy`` or ``llm``), so a
        model-read answer is labelled as one.

        Shared by the legacy single-metric path and the fragment (composed) path so both
        run through exactly the same authorization and execution. Returns None when
        execution is skipped or fails soft; raises on a policy denial.
        """
        # Tier-1 data-level authorization gate. Tier-1 previously called
        # the executor directly without firewall.evaluate(), bypassing the grant
        # profile (executors only call .validate(), never .evaluate()). Evaluate
        # AFTER the no-executor/no-sql_template guard above so the clean "skipped"
        # path is preserved and an empty sql_template never hits a firewall parse
        # failure. Execute the authorized (possibly rewritten) SQL, not the raw
        # template, so any future row-filter rewrite cannot be bypassed.
        #
        # Empty profile = no data-level restriction by design (sql_firewall.py
        # "sparse opt-in"); this terminal deny only fires when a restrictive
        # profile is supplied. The profile is caller-supplied today; wiring the
        # authorizer-RESOLVED profile is the Cedar follow-up (see MR notes).
        fw_start = time.perf_counter()
        try:
            fw_result = self._firewall.evaluate(metric_sql, profile, namespace=namespace)
        except Exception as e:
            fw_ms = int((time.perf_counter() - fw_start) * 1000)
            trace.record(
                StepId.T1_FIREWALL,
                "error",
                fw_ms,
                detail=client_error_detail(e),
                tool_used="sql-firewall",
            )
            logger.warning(
                "tier1_firewall_error", namespace=namespace, metric=metric_match.metric_name, error=str(e)[:200]
            )
            return None

        fw_ms = int((time.perf_counter() - fw_start) * 1000)
        # Display label — these details are rendered in the rationale panel.
        principal_label = display_principal(profile) or "unknown"
        if fw_result.denied:
            trace.record(
                StepId.T1_AUTHORIZE,
                "denied",
                fw_ms,
                detail={"principal": principal_label, "decision": "deny"},
                tool_used="cedar",
            )
            trace.record(
                StepId.T1_FIREWALL,
                "denied",
                fw_ms,
                detail={"reason": fw_result.reason},
                tool_used="sql-firewall",
            )
            logger.warning("tier1_firewall_denied", namespace=namespace, reason=fw_result.reason)
            raise AccessDeniedError(fw_result.reason)
        trace.record(
            StepId.T1_AUTHORIZE,
            "allow",
            fw_ms,
            detail={"principal": principal_label, "decision": "allow"},
            tool_used="cedar",
        )
        trace.record(
            StepId.T1_FIREWALL,
            "success",
            fw_ms,
            detail={"decision": "authorized"},
            tool_used="sql-firewall",
        )

        if is_tier1_metric_preview(options):
            show_sql = self._resolve_include_sql(options, namespace, profile)
            return preview_response(
                1, trace, sql=fw_result.authorized_sql if show_sql else None, confidence=metric_match.match_confidence
            )

        exec_start = time.perf_counter()
        timeout_seconds = self._metric_execution_timeout(deadline, namespace, trace)
        if timeout_seconds is None:
            return None
        max_rows = example_limit + 1 if example_limit is not None else 1000
        prepared_plan = await self._prepare_metric_execution_plan(
            metric_match,
            fw_result.authorized_sql,
            profile,
            namespace,
            trace,
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
            exec_start=exec_start,
        )
        try:
            result = await self._run_metric_query(
                prepared_plan,
                fw_result.authorized_sql,
                metric_match,
                namespace=namespace,
                max_rows=max_rows,
                timeout_seconds=timeout_seconds,
                use_explicit_max_rows=example_limit is not None,
            )
            if result is None:
                # A broken executor returning nothing is a failed execution, not a
                # 500 on ``None.row_count`` below — parity with governed.run_metric_sql.
                raise TypeError("executor returned no result")
        except Exception as e:
            self._raise_metric_execution_failure(
                e,
                metric_match=metric_match,
                namespace=namespace,
                trace=trace,
                exec_start=exec_start,
                timeout_seconds=timeout_seconds,
            )

        if example_limit is not None and len(result.rows) > example_limit:
            result = replace(result, rows=result.rows[:example_limit], row_count=example_limit, truncated=True)
        exec_ms = int((time.perf_counter() - exec_start) * 1000)
        # enrich with row_count/truncated already in-hand on the
        # executor QueryResult; (A2) record the executing component.
        trace.record(
            StepId.T1_EXECUTE,
            "success",
            exec_ms,
            detail={
                "rowCount": result.row_count,
                "table": metric_match.data_source_id or "unknown",
                "truncated": result.truncated,
                "timeoutSeconds": timeout_seconds,
                # (A2) executing engine — athena | redshift | jdbc.
                "engine": result.engine or "unknown",
            },
            tool_used="sql-engine",
        )

        # Runtime SHACL validation of Tier-1 result rows, shared by the single-metric
        # and fragment paths. Recorded as a shacl_validate trace step; per-request
        # blocking may then withhold rows.
        # Validate against the columns the executor actually returned: a fragment
        # (composed) match declares none, so its declared list would skip validation.
        # When neither gives any, the row keys are the columns.
        answer_columns = _answer_columns(metric_match.columns, result.rows)
        validated_columns = list(result.columns or []) or answer_columns
        if not validated_columns and result.rows:
            validated_columns = list(result.rows[0].keys())
        t1_shacl_outcome = await self._run_shacl_validation(
            rows=result.rows,
            columns=validated_columns,
            namespace=namespace,
            ontology_version=None,
            trace=trace,
            explain=self._resolve_explain(options),
            deadline=deadline,
        )
        t1_rows = result.rows
        if self._resolve_blocking(options, self._shacl_blocking):
            t1_rows = self._apply_shacl_blocking(
                result.rows,
                t1_shacl_outcome,
                namespace=namespace,
                trace=trace,
            )

        return InvokeResponse(
            result=self._assembler.assemble_tier1(
                partial=example_limit is not None and result.truncated,
                rows=t1_rows,
                columns=answer_columns,
                metric_name=metric_match.metric_name,
                sql_used=metric_sql,
                trace=trace,
                namespace=namespace,
                principal=display_principal(profile),
                # fuzzy near-miss reports its similarity as confidence (<1.0);
                # exact name/synonym stays deterministic 1.0.
                match_confidence=metric_match.match_confidence,
                match_source=metric_match.match_source,
                matched_by=matched_by or self._matched_by(metric_match.match_source),
                stage=stage,
                model_id=model_id,
                include_sql=self._resolve_include_sql(options, namespace, profile),
            )
        )

    def _fragment_budget_s(self, deadline: Deadline | None) -> float:
        """Time the fragment path may spend before execution (value index + matching).

        Capped so a cold value index can't eat the request; leaves room for the query and
        for lower tiers if it times out.
        """
        cap = _FRAGMENT_RESOLVE_BUDGET_S
        if deadline is None:
            return cap
        return max(0.1, min(cap, deadline.remaining_s() / 2))

    def _matched_by(self, match_source: str) -> str | None:
        """The answer's ``matchedBy``: the fragment path's matcher mode; None for a governed-metric match."""
        if match_source == "fragment":
            return _matcher_name(self._fragment_matcher)
        return None

    def _enforce_allowed_metrics(
        self,
        metric_match: MetricMatch,
        profile: dict,
        namespace: str,
        trace: TraceCollector,
        t1_ms: int,
    ) -> None:
        """Enforce the principal's ``allowedMetrics`` grant, raising on a deny.

        Runs for BOTH Tier-1 exits — an executed match and a residual-declined one
        — so a metric the principal may not use is denied uniformly. If it only
        guarded execution, the declined path would forward a forbidden metric's
        formula/description into the Tier-2 prompt (an authorization bypass a caller
        could trigger simply by appending a qualifier).

        The grant rule itself is ``_metric_allowed`` (fail closed: an explicitly EMPTY
        ``allowedMetrics`` permits nothing — the same empty-vs-absent bug fixed for
        tableAllowlist in sql_firewall.py), shared with the fragment decline context.
        """
        if not _metric_allowed(profile, metric_match.metric_id, metric_match.metric_name):
            principal_id = profile.get("userId", "unknown")
            # Trace details are rendered verbatim in the rationale panel ("Access
            # denied for principal X"), so they carry the display label; the log
            # below keeps the sub, which is the stable correlation key across requests.
            principal_label = display_principal(profile) or "unknown"
            reason = "Access denied"
            trace.record(
                StepId.T1_AUTHORIZE,
                "denied",
                t1_ms,
                detail={"principal": principal_label, "decision": "deny", "reason": reason},
                tool_used="grant-profile",
            )
            logger.warning(
                "tier1_allowed_metrics_denied",
                namespace=namespace,
                principal=principal_id,
            )
            raise AccessDeniedError(reason)

    async def _run_shacl_validation(
        self,
        *,
        rows: list[dict],
        columns: list[str],
        namespace: str,
        ontology_version: str | None,
        trace: TraceCollector,
        explain: bool = False,
        deadline: Deadline | None = None,
        sql: str | None = None,
    ) -> ValidationOutcome | None:
        """Validate result rows against published SHACL shapes.

        When ``explain`` is True and violations are found, an INDEPENDENT,
        opt-in denial-explanation step (``coa_serve.shacl.explain``) turns the
        violation messages into a plain-language ``shaclExplanation`` on the
        trace detail. That step is fail-open and never affects validation or
        blocking; it is skipped entirely when ``explain`` is False, when there
        are no violations, or when no LLM client is wired.

        Always-on when a validator is wired. Records a ``shacl_validate`` trace step
        and returns the ``ValidationOutcome`` so the caller can apply per-request
        blocking (withhold flagged rows). By itself this method NEVER mutates
        ``rows`` — blocking is the caller's responsibility.

        Robustness contract, each surfaced as an
        explicit skip reason on the trace + metrics:
          • kill switch off  → skip ``disabled`` (~0ms)
          • row count > cap   → skip ``row_cap`` (never build a huge graph)
          • pyshacl raises    → skip ``validator_error`` (fail-open)
          • pyshacl times out → skip ``validator_timeout`` (fail-open, query returns)
          • no executor slot  → skip ``validator_saturated`` (shed load, fail-open)
        The pruning early-exits (no_shapes / no_constrained_column / pruned / empty)
        are decided inside ``validator.validate`` and returned as their own reasons.

        ``pyshacl.validate`` is CPU-bound pure Python (GIL-bound), so it runs on a
        DEDICATED bounded ``ThreadPoolExecutor`` (not asyncio's shared default pool)
        and is wrapped in ``asyncio.wait_for`` so a pathological shape/graph cannot
        stall the request indefinitely.
        """
        if self._shacl_validator is None or not rows or not columns:
            return None

        version = _shacl_artifact_version(ontology_version)
        # A renamed column (``status AS state``) is checked as its source column.
        rows, columns = _with_source_column_names(rows, columns, sql)

        # Kill switch: disable the whole feature at runtime without a redeploy.
        if not self._shacl_validation_enabled:
            self._record_shacl_skip(trace, rows, SkipReason.DISABLED, 0)
            self._emit_shacl_metrics(SkipReason.DISABLED, namespace, 0, 0)
            return ValidationOutcome.skip(SkipReason.DISABLED)

        # Circuit breaker: never build an RDF graph for an unbounded result set.
        # With no published rules there is nothing the cap would leave unchecked.
        if len(rows) > self._shacl_max_validation_rows and not await self._namespace_has_shapes(namespace, version):
            self._record_shacl_skip(trace, rows, SkipReason.NO_SHAPES, 0)
            self._emit_shacl_metrics(SkipReason.NO_SHAPES, namespace, 0, 0)
            return ValidationOutcome.skip(SkipReason.NO_SHAPES)
        if len(rows) > self._shacl_max_validation_rows:
            logger.info(
                "shacl_row_cap_exceeded",
                namespace=namespace,
                rows=len(rows),
                cap=self._shacl_max_validation_rows,
            )
            self._record_shacl_skip(
                trace,
                rows,
                SkipReason.ROW_CAP,
                0,
                extra={"resultRowCount": len(rows), "rowCap": self._shacl_max_validation_rows},
            )
            self._emit_shacl_metrics(SkipReason.ROW_CAP, namespace, 0, 0)
            return ValidationOutcome.skip(SkipReason.ROW_CAP)

        start = time.perf_counter()
        # Clamp the pyshacl wall-clock bound to the request's
        # remaining budget when a deadline is in play (never longer than the
        # configured bound). If almost no budget remains, skip without starting
        # work — fail-open, query returns. Mirrors the Tier-1 deadline early-exit.
        effective_timeout_s = float(self._shacl_timeout_s)
        if deadline is not None:
            remaining = deadline.remaining_s()
            if remaining < _SHACL_MIN_BUDGET_S:
                # The request ran out of time before the check could start: its own
                # reason, kept off the validator-timeout alarm.
                duration_ms = int((time.perf_counter() - start) * 1000)
                self._record_shacl_skip(trace, rows, SkipReason.DEADLINE_EXHAUSTED, duration_ms)
                self._emit_shacl_metrics(SkipReason.DEADLINE_EXHAUSTED, namespace, 0, duration_ms)
                return ValidationOutcome.skip(SkipReason.DEADLINE_EXHAUSTED)
            effective_timeout_s = min(effective_timeout_s, remaining)
        # Bound concurrency to the worker count. A ThreadPoolExecutor queue is
        # unbounded, so without this gate genuine overload would queue without
        # bound and every caller would merely time out; instead we shed the
        # excess immediately as VALIDATOR_SATURATED (the honest, alarm-visible
        # signal). The semaphore is created eagerly in __init__.
        if self._shacl_semaphore.locked():
            duration_ms = int((time.perf_counter() - start) * 1000)
            logger.warning("shacl_validation_saturated", namespace=namespace, workers=self._shacl_executor_workers)
            self._record_shacl_skip(trace, rows, SkipReason.VALIDATOR_SATURATED, duration_ms)
            self._emit_shacl_metrics(SkipReason.VALIDATOR_SATURATED, namespace, 0, duration_ms)
            return ValidationOutcome.skip(SkipReason.VALIDATOR_SATURATED)

        try:
            await self._shacl_semaphore.acquire()
        except Exception:  # pragma: no cover - acquire on a live loop does not raise
            return ValidationOutcome.skip(SkipReason.VALIDATOR_SATURATED)
        # A permit handed to a timed-out-but-still-running
        # worker must NOT be released in ``finally`` — that frees the slot while
        # the orphan pyshacl thread still occupies an executor worker, so the
        # NEXT call sees an unlocked semaphore, acquires, and QUEUES behind the
        # orphan on the bounded pool instead of shedding VALIDATOR_SATURATED.
        # When we time out we instead transfer permit ownership to the future's
        # done-callback (released when the orphan ACTUALLY finishes) and suppress
        # the finally-release. Every other exit releases immediately as before.
        permit_handed_off = False
        # Collect each plugin's outcome AS it finishes, so that if
        # the composite times out mid-run we can still surface (and block on) the
        # plugins that DID complete — typically the constraints plugin, which runs
        # first — instead of discarding the whole result. The worker thread appends
        # under this lock; the timeout handler reads it under the same lock.
        partial_lock = threading.Lock()
        partial_results: list[tuple[str, ValidationOutcome]] = []

        def _collect_partial(plugin_name: str, plugin_outcome: ValidationOutcome) -> None:
            with partial_lock:
                partial_results.append((plugin_name, plugin_outcome))

        try:
            # Submission-time failures (pool shut down -> RuntimeError; misconfigured
            # worker count on direct construction -> ThreadPoolExecutor ValueError)
            # are SATURATION/config, kept SEPARATE from the validator body so a
            # RuntimeError raised INSIDE validate() is not misattributed. Fail open.
            try:
                # Submit to the executor DIRECTLY (not loop.run_in_executor) so we
                # keep a handle to the underlying concurrent.futures.Future (cfut).
                # asyncio.wait_for CANCELS its asyncio wrapper on timeout, which
                # makes the wrapper done() immediately — a done-callback on the
                # WRAPPER would fire on the next loop tick (while the orphan thread
                # is still running) and hand the permit straight back. The permit
                # transfer below must therefore hang off cfut, which resolves only
                # when the worker thread TRULY finishes.
                # Pass the partial-result sink only to a validator that
                # accepts it (the production CompositeValidator does). Test stubs
                # and any legacy validator with the 4-arg signature are called
                # without it, so introducing the sink can't break them.
                _accepts_sink = "partial_sink" in inspect.signature(self._shacl_validator.validate).parameters
                if _accepts_sink:
                    _run_validate = lambda: self._shacl_validator.validate(  # noqa: E731
                        rows=rows,
                        columns=columns,
                        namespace=namespace,
                        ontology_version=version,
                        partial_sink=_collect_partial,
                    )
                else:
                    _run_validate = lambda: self._shacl_validator.validate(  # noqa: E731
                        rows=rows,
                        columns=columns,
                        namespace=namespace,
                        ontology_version=version,
                    )
                cfut = self._get_shacl_executor().submit(_run_validate)
                fut = asyncio.wrap_future(cfut)
            except (RuntimeError, ValueError) as e:
                duration_ms = int((time.perf_counter() - start) * 1000)
                logger.warning("shacl_validation_saturated", namespace=namespace, error=type(e).__name__)
                self._record_shacl_skip(trace, rows, SkipReason.VALIDATOR_SATURATED, duration_ms)
                self._emit_shacl_metrics(SkipReason.VALIDATOR_SATURATED, namespace, 0, duration_ms)
                return ValidationOutcome.skip(SkipReason.VALIDATOR_SATURATED)

            # Awaiting surfaces the validator BODY's exceptions (incl. RuntimeError)
            # -> VALIDATOR_ERROR, and the timeout -> VALIDATOR_TIMEOUT.
            timed_out_partial = False
            try:
                outcome = await asyncio.wait_for(fut, timeout=effective_timeout_s)
            except TimeoutError:
                # The worker thread keeps running (Python can't kill it). HOLD the
                # bounded semaphore slot until that orphan ACTUALLY completes by
                # releasing in the UNDERLYING future's done-callback (cfut, not the
                # wait_for-cancelled wrapper), so a run of timeouts sheds NEW work as
                # saturation rather than growing the executor queue without bound.
                # Fail open.
                self._release_permit_when_done(cfut)
                permit_handed_off = True
                # The composite runs plugins in order (constraints
                # first) and reports each via partial_sink BEFORE the next starts.
                # If any plugin FINISHED before the deadline, its violations are
                # real and must still be surfaced + blocked on — discarding the
                # whole outcome would silently drop a committed BLOCKING result.
                # Snapshot what completed; merge it and fall through to the normal
                # detail/blocking path. The in-flight plugin's partial work is NOT
                # read (the orphan thread still owns it) — only whole-plugin
                # results that the sink recorded are used.
                with partial_lock:
                    recovered = list(partial_results)
                # Keep only plugins that actually produced a usable (non-skipped)
                # result; a plugin that itself skipped carries nothing to block on.
                usable = [(n, o) for (n, o) in recovered if not o.skipped]
                if usable:
                    outcome = merge_outcomes(usable)
                    # The unfinished plugin's rules were never checked: mark the
                    # outcome as a partial timeout so the metric counts it and
                    # blocking mode fails closed instead of passing unverified rows.
                    outcome.skip_reason = SkipReason.VALIDATOR_TIMEOUT
                    timed_out_partial = True
                    logger.warning(
                        "shacl_validation_timeout_partial",
                        namespace=namespace,
                        timeout_s=self._shacl_timeout_s,
                        plugins_completed=[n for (n, _o) in usable],
                    )
                    # Fall through to the shared detail/trace/blocking path below,
                    # which will mark the step partial via ``timed_out_partial``.
                else:
                    duration_ms = int((time.perf_counter() - start) * 1000)
                    logger.warning("shacl_validation_timeout", namespace=namespace, timeout_s=self._shacl_timeout_s)
                    self._record_shacl_skip(trace, rows, SkipReason.VALIDATOR_TIMEOUT, duration_ms)
                    self._emit_shacl_metrics(SkipReason.VALIDATOR_TIMEOUT, namespace, 0, duration_ms)
                    return ValidationOutcome.skip(SkipReason.VALIDATOR_TIMEOUT)
            except Exception as e:  # service boundary: informational feature never breaks a query
                # Log the exception TYPE only, never str(e): a pyshacl/rdflib error over
                # a row-derived graph can embed the offending literal (PII risk).
                duration_ms = int((time.perf_counter() - start) * 1000)
                logger.warning("shacl_validation_unexpected_error", namespace=namespace, error=type(e).__name__)
                self._record_shacl_skip(trace, rows, SkipReason.VALIDATOR_ERROR, duration_ms)
                self._emit_shacl_metrics(SkipReason.VALIDATOR_ERROR, namespace, 0, duration_ms)
                return ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)
        finally:
            if not permit_handed_off:
                self._shacl_semaphore.release()

        duration_ms = int((time.perf_counter() - start) * 1000)
        # Grouped aggregate over the FULL warning set (exact per-shape/constraint
        # totals) + distinct shapes with a violation — computed BEFORE capping the
        # raw list so the grouped summary stays accurate at scale.
        violations_by_group = group_violations(outcome.warnings)
        shapes_with_violations = len({g["shape"] for g in violations_by_group})
        all_warnings = outcome.warnings_as_dicts()
        # Cap the raw per-row list carried on the trace; the grouped aggregate above
        # already conveys the full picture, so this bounds the response payload.
        warnings = all_warnings[:MAX_SERIALIZED_WARNINGS]
        # Every flagged row position, apart from the capped list above, so a shown
        # row is never unmarked only because its warnings fell past the cap.
        flagged_rows = sorted({w["row"] for w in all_warnings})
        detail: dict = {
            "rowsValidated": len(rows),
            "violationCount": len(all_warnings),
            "constraintsChecked": outcome.constraints_checked,
            "rulesChecked": outcome.rules_checked,
            "shapesEvaluated": outcome.shapes_evaluated,
            "shapesWithViolations": shapes_with_violations,
            "violationsByGroup": violations_by_group,
        }
        _attach_rules_applied(detail, outcome)
        if outcome.rules_skipped_unprojected:
            # Cross-field rules left out because a column they read was not returned.
            detail["rulesSkippedUnprojected"] = outcome.rules_skipped_unprojected
        # Name the columns that carried NO constraint so "rowsValidated:
        # 50" is never read as "all 50 rows fully validated". Capped so a wide
        # projection cannot bloat the trace payload.
        if outcome.unvalidated_columns:
            detail["unvalidatedColumns"] = outcome.unvalidated_columns[:MAX_UNVALIDATED_COLUMNS]
            detail["unvalidatedColumnCount"] = len(outcome.unvalidated_columns)
        if outcome.skipped and outcome.reason:
            detail["skipReason"] = outcome.reason
        elif outcome.reason:
            # Some rules could not be checked (a plugin errored or timed out);
            # the violations shown are from the parts that did run.
            detail["partialError"] = outcome.reason
            detail["partial"] = True
        # When the composite timed out but a plugin (constraints) had already
        # finished, the surfaced violations are a PARTIAL view — rules may not have
        # run. Mark the step so the UI/caller can disclose "validated against
        # constraints; rule checks timed out" rather than implying full coverage.
        if timed_out_partial:
            detail["partial"] = True
            detail["partialReason"] = SkipReason.VALIDATOR_TIMEOUT.value
        # Opt-in, INDEPENDENT denial-explanation enrichment (see
        # coa_serve.shacl.explain). Gated on: caller opted in, validation ran,
        # and there is at least one violation to explain. Fail-open — a None
        # result (no client / no violations / any error) simply omits the field.
        if explain and not outcome.skipped and all_warnings:
            from .shacl.explain import explain_violations

            # Prefer the hot provider (TTL-refreshed) so an operator's SSM edit to
            # explain-guardrail-id takes effect without a redeploy; fall back to the
            # frozen startup value when no provider was wired.
            explain_guardrail_id = (
                self._shacl_explain_guardrail_id_provider()
                if self._shacl_explain_guardrail_id_provider is not None
                else self._shacl_explain_guardrail_id
            )
            explanation = await explain_violations(
                self._bedrock_client,
                all_warnings,
                rows,
                namespace=namespace,
                guardrail_id=explain_guardrail_id or None,
                language=current_label_preference().preferred_tag,
            )
            if explanation:
                detail["shaclExplanation"] = explanation
        trace.record(
            StepId.SHACL_VALIDATE,
            outcome.status,
            duration_ms,
            detail=detail,
            tool_used="pyshacl",
            conformance_warnings=warnings or None,
            flagged_rows=flagged_rows[:MAX_FLAGGED_ROWS] or None,
            flagged_row_count=len(flagged_rows) or None,
        )
        self._emit_shacl_metrics(outcome.skip_reason, namespace, len(all_warnings), duration_ms)

        # Structured violation logging — one aggregated log per validation so
        # violations are queryable in CloudWatch Logs. Uses the FULL warning set
        # (not the payload-capped list) so the logged aggregates are exact.
        if outcome.skipped:
            return outcome
        if all_warnings:
            shape_counts: dict[str, int] = {}
            for w in all_warnings:
                shape_counts[w["shape"]] = shape_counts.get(w["shape"], 0) + 1
            logger.info(
                "shacl_violations",
                namespace=namespace,
                ontology_version=version,
                violation_count=len(all_warnings),
                rows_validated=len(rows),
                rows_flagged=len({w["row"] for w in all_warnings}),
                shape_counts=shape_counts,
                duration_ms=duration_ms,
            )
        else:
            logger.debug(
                "shacl_validation_conformant",
                namespace=namespace,
                rows_validated=len(rows),
                duration_ms=duration_ms,
            )
        return outcome

    async def _run_tier3_shacl_validation(
        self,
        *,
        namespace: str,
        ontology_version: str | None,
        trace: TraceCollector,
        explain: bool = False,
        synthesized_answer: str | None = None,
        deadline: Deadline | None = None,
        guardrail_blocked: bool = False,
        hide_governed: bool = False,
    ) -> None:
        """Tier-3 (document/graph source) SHACL validation.

        ``hide_governed`` (a caller whose grant declares ``allowedMetrics``)
        leaves the governed-metrics graph out of the fetch, as the traverser does.

        Tier-3 answers from retrieved passages and produces NO rows, so the
        row-based :meth:`_run_shacl_validation` cannot feed it. Instead we fetch
        the namespace's typed A-Box instances straight from the graph store (the
        same Neptune client + named-graph prefix the Tier-3 traverser uses),
        build an rdflib data graph, and validate it with
        :meth:`RuntimeShaclValidator.validate_graph`. The focus nodes are the
        instances' real IRIs, surfaced on each warning's ``focusNode``.

        Emits the SAME ``shacl_validate`` trace step shape as the row path
        (``violationsByGroup`` / ``shapesEvaluated`` / optional
        ``shaclExplanation``) so the Playground DQ panel renders identically.
        Purely informational and fail-open: a missing validator, missing graph
        client, empty graph, or any error records a benign skip and never breaks
        the Tier-3 response. Does NOT block (Tier-3 has no rows to withhold).

        A guardrail-blocked answer is skipped first (``guardrail_blocked``), before
        any shapes probe or graph read. The shapes probe runs off the event loop,
        and the graph build and pyshacl run share one deadline, so the whole step
        stays inside the configured timeout.
        """
        if self._shacl_validator is None:
            return
        if guardrail_blocked:
            self._graph_skip(trace, namespace, SkipReason.GUARDRAIL_BLOCKED, 0)
            return
        # Namespace-graph check switch (default on). When off, record a benign skip
        # so the trace honestly shows the check was gated (not silently absent),
        # and spend no Neptune fetch / pyshacl budget and touch no instance IRIs.
        # The DR row check has its own switch and does not gate this.
        if not self._shacl_graph_validation_enabled:
            self._graph_skip(trace, namespace, SkipReason.GRAPH_VALIDATION_DISABLED, 0)
            return
        # Kill switch: same runtime toggle as the row path.
        if not self._shacl_validation_enabled:
            self._graph_skip(trace, namespace, SkipReason.DISABLED, 0)
            return

        start = time.perf_counter()
        # One wall-clock budget for the whole step (shapes probe, graph build and
        # pyshacl run): the configured timeout, clamped to the request's remaining
        # budget. If almost nothing is left, skip without starting work.
        end = time.monotonic() + float(self._shacl_timeout_s)
        if deadline is not None:
            if deadline.remaining_s() < _SHACL_MIN_BUDGET_S:
                self._graph_skip(trace, namespace, SkipReason.DEADLINE_EXHAUSTED, 0)
                return
            end = min(end, time.monotonic() + deadline.remaining_s())

        # Shed before any work, including the Neptune fetch, when the SHACL
        # workers are all busy.
        if self._shacl_semaphore.locked():
            logger.warning(
                "tier3_shacl_validation_saturated", namespace=namespace, workers=self._shacl_executor_workers
            )
            self._graph_skip(trace, namespace, SkipReason.VALIDATOR_SATURATED, 0)
            return

        # Check shapes EXIST before spending any Neptune fetch budget. The probe
        # reads (and on a miss, fetches and parses) the shapes artifact, which is
        # blocking I/O, so it runs on the SHACL executor behind the same permit
        # as validation, under the step's budget. has_shapes is fail-open (a load
        # error returns True), so this never wrongly suppresses validation.
        _probe_version = _shacl_artifact_version(ontology_version)
        await self._shacl_semaphore.acquire()
        probe_handed_off = False
        try:
            probe = self._get_shacl_executor().submit(self._shacl_validator.has_shapes, namespace, _probe_version)
            try:
                _has_shapes = await asyncio.wait_for(
                    asyncio.wrap_future(probe), timeout=max(0.0, end - time.monotonic())
                )
            except TimeoutError:
                # the probe thread keeps its permit until it really finishes
                self._release_permit_when_done(probe)
                probe_handed_off = True
                duration_ms = int((time.perf_counter() - start) * 1000)
                self._graph_skip(trace, namespace, SkipReason.VALIDATOR_TIMEOUT, duration_ms)
                return
        except Exception as e:  # has_shapes is itself fail-open; keep validating
            logger.debug("tier3_shacl_shape_probe_failed", namespace=namespace, error=type(e).__name__)
            _has_shapes = True
        finally:
            if not probe_handed_off:
                self._shacl_semaphore.release()
        if not _has_shapes:
            self._graph_skip(trace, namespace, SkipReason.NO_SHAPES, 0)
            return

        # Reuse the Tier-3 traverser's graph client + named-graph template. When
        # Tier-3 has no traverser wired (structured-only deploy) there is nothing
        # to validate a document source against — skip silently.
        traverser = getattr(self._knowledge_retriever, "_graph", None)
        graph_client = getattr(traverser, "_graph", None) if traverser is not None else None
        graph_uri_template = getattr(traverser, "_graph_uri_template", None) if traverser is not None else None
        if graph_client is None or not graph_uri_template:
            # Observable skip (not a silent return): a structured-only / lexical
            # deploy with no graph traverser wired has nothing to validate a
            # document source against. Recorded so the live trace shows WHY.
            logger.info(
                "tier3_shacl_no_graph_client",
                namespace=namespace,
                has_traverser=traverser is not None,
                has_client=graph_client is not None,
                has_template=bool(graph_uri_template),
            )
            self._graph_skip(trace, namespace, SkipReason.EMPTY, 0)
            return

        from .query_utils import namespace_graph_prefix

        version = _shacl_artifact_version(ontology_version)
        prefix = namespace_graph_prefix(graph_uri_template, namespace)
        if not prefix:
            logger.info("tier3_shacl_no_prefix", namespace=namespace, template=str(graph_uri_template))
            self._graph_skip(trace, namespace, SkipReason.EMPTY, 0)
            return

        effective_timeout_s = max(0.0, end - time.monotonic())
        adapter = Tier3GraphToRdf(graph_client, max_triples=self._shacl_max_graph_triples)
        # Bound the Neptune A-Box fetch with the same wall-clock guard: a slow
        # graph store must not stall the request past the budget.
        try:
            data_graph = await asyncio.wait_for(
                adapter.build_graph(namespace, prefix, hide_governed=hide_governed),
                timeout=effective_timeout_s,
            )
        except TimeoutError:
            duration_ms = int((time.perf_counter() - start) * 1000)
            logger.warning(
                "tier3_shacl_graph_build_timeout", namespace=namespace, timeout_s=round(effective_timeout_s, 3)
            )
            self._graph_skip(trace, namespace, SkipReason.VALIDATOR_TIMEOUT, duration_ms)
            return
        except Exception as e:  # service boundary: informational feature never breaks a query
            duration_ms = int((time.perf_counter() - start) * 1000)
            logger.warning("tier3_shacl_graph_build_error", namespace=namespace, error=type(e).__name__)
            self._graph_skip(trace, namespace, SkipReason.VALIDATOR_ERROR, duration_ms)
            return

        if adapter.fetch_failed:
            # The read failed: the empty graph says nothing about the data.
            duration_ms = int((time.perf_counter() - start) * 1000)
            self._graph_skip(trace, namespace, SkipReason.VALIDATOR_ERROR, duration_ms)
            return

        if len(data_graph) == 0:
            duration_ms = int((time.perf_counter() - start) * 1000)
            # EMPTY is the honest reason: no typed instances in the named graph to
            # validate (a pure-passage namespace). Recorded so the UI shows the
            # step ran and found nothing to check, not that it silently skipped.
            self._graph_skip(trace, namespace, SkipReason.EMPTY, duration_ms)
            return

        # Tier-3 pyshacl shares the row path's semaphore: shed new work as
        # VALIDATOR_SATURATED when every slot is taken, and hold the slot for the
        # whole run, so timeouts shed rather than grow the executor queue.
        if self._shacl_semaphore.locked():
            duration_ms = int((time.perf_counter() - start) * 1000)
            logger.warning(
                "tier3_shacl_validation_saturated", namespace=namespace, workers=self._shacl_executor_workers
            )
            self._graph_skip(trace, namespace, SkipReason.VALIDATOR_SATURATED, duration_ms)
            return

        # The validate stage gets only what the build stage left of the same budget.
        remaining_timeout_s = end - time.monotonic()
        if remaining_timeout_s < _SHACL_MIN_BUDGET_S:
            duration_ms = int((time.perf_counter() - start) * 1000)
            self._graph_skip(trace, namespace, SkipReason.VALIDATOR_TIMEOUT, duration_ms)
            return

        await self._shacl_semaphore.acquire()
        # pyshacl is GIL-bound CPU work — run it on the dedicated bounded executor
        # with the same wall-clock guard as the row path. validate_graph loads
        # shapes + runs pyshacl + parses results.
        # Identical to the row path — on timeout the permit is
        # handed to the orphan future's done-callback (held until the still-running
        # pyshacl thread finishes) instead of being freed in ``finally``, so the
        # next Tier-3 call sheds VALIDATOR_SATURATED rather than queueing behind it.
        permit_handed_off = False
        try:
            try:
                # Submit directly so we hold the underlying concurrent.futures.Future
                # (cfut). wait_for cancels its asyncio wrapper on timeout, so a
                # done-callback on the wrapper would release on the next tick while
                # the orphan pyshacl thread still runs — the permit transfer must
                # hang off cfut, which resolves only on true thread completion.
                cfut = self._get_shacl_executor().submit(
                    lambda: self._shacl_validator.validate_graph(data_graph, namespace, version),
                )
                fut = asyncio.wrap_future(cfut)
            except (RuntimeError, ValueError) as e:
                duration_ms = int((time.perf_counter() - start) * 1000)
                logger.warning("tier3_shacl_validation_saturated", namespace=namespace, error=type(e).__name__)
                self._graph_skip(trace, namespace, SkipReason.VALIDATOR_SATURATED, duration_ms)
                return
            try:
                outcome = await asyncio.wait_for(fut, timeout=remaining_timeout_s)
            except TimeoutError:
                # Orphan thread keeps running: hold the slot until it finishes so a
                # run of timeouts sheds rather than growing the pool queue.
                # Release off the UNDERLYING future (cfut), not the cancelled wrapper.
                self._release_permit_when_done(cfut)
                permit_handed_off = True
                duration_ms = int((time.perf_counter() - start) * 1000)
                logger.warning(
                    "tier3_shacl_validation_timeout", namespace=namespace, timeout_s=round(remaining_timeout_s, 3)
                )
                self._graph_skip(trace, namespace, SkipReason.VALIDATOR_TIMEOUT, duration_ms)
                return
            except Exception as e:  # service boundary: informational feature never breaks a query
                duration_ms = int((time.perf_counter() - start) * 1000)
                logger.warning("tier3_shacl_validation_unexpected_error", namespace=namespace, error=type(e).__name__)
                self._graph_skip(trace, namespace, SkipReason.VALIDATOR_ERROR, duration_ms)
                return
        finally:
            if not permit_handed_off:
                self._shacl_semaphore.release()

        duration_ms = int((time.perf_counter() - start) * 1000)
        if outcome.skipped:
            self._record_shacl_skip(trace, [], outcome.skip_reason or SkipReason.EMPTY, duration_ms)
            self._emit_shacl_metrics(outcome.skip_reason, namespace, 0, duration_ms)
            return

        violations_by_group = group_violations(outcome.warnings)
        shapes_with_violations = len({g["shape"] for g in violations_by_group})
        all_warnings = outcome.warnings_as_dicts()
        warnings = all_warnings[:MAX_SERIALIZED_WARNINGS]
        # instancesValidated mirrors rowsValidated on the row path: how many
        # instances were checked. instancesWithViolations is how many of them
        # had at least one warning.
        detail: dict = {
            "instancesValidated": adapter.subject_count,
            "instancesWithViolations": len({w["row"] for w in all_warnings}),
            "violationCount": len(all_warnings),
            "constraintsChecked": outcome.constraints_checked,
            "rulesChecked": outcome.rules_checked,
            "shapesEvaluated": outcome.shapes_evaluated,
            "shapesWithViolations": shapes_with_violations,
            "violationsByGroup": violations_by_group,
            "source": "tier3-graph",
            # Honest scope: how many graph subjects were checked, and whether the
            # namespace was larger than the cap (only whole instances are kept).
            "graphSubjectCount": adapter.subject_count,
            "truncated": adapter.truncated,
        }
        _attach_rules_applied(detail, outcome)
        if outcome.reason:
            # One plugin errored or timed out: the violations shown are from the
            # plugins that did run, and the step status is "partial".
            detail["partialError"] = outcome.reason
            detail["partial"] = True
        if explain and all_warnings:
            from .shacl.explain import explain_violations

            explain_guardrail_id = (
                self._shacl_explain_guardrail_id_provider()
                if self._shacl_explain_guardrail_id_provider is not None
                else self._shacl_explain_guardrail_id
            )
            # rows=[] — the explainer uses warnings only (row values are never sent,
            # by privacy design); a graph source has no flat rows anyway.
            explanation = await explain_violations(
                self._bedrock_client,
                all_warnings,
                [],
                namespace=namespace,
                guardrail_id=explain_guardrail_id or None,
                language=current_label_preference().preferred_tag,
            )
            if explanation:
                detail["shaclExplanation"] = explanation

        # s1 Answer-faithfulness gate: compare the synthesized answer's disposition
        # (approve / permit / eligible vs. decline / flag) against the SHACL
        # outcome. Flags the silent-trust-failure case where the prose approves an
        # entity that just failed blocking constraints. Deterministic, additive,
        # fail-open — never blocks, never mutates the answer, never raises.
        try:
            from .shacl.answer_faithfulness import FaithfulnessVerdict, assess_answer_faithfulness

            faithfulness = assess_answer_faithfulness(
                synthesized_answer=synthesized_answer,
                conforms=not all_warnings,
                violation_warnings=all_warnings,
            )
            detail["answerFaithfulness"] = faithfulness.to_dict()
            if faithfulness.verdict is FaithfulnessVerdict.CONTRADICTORY:
                # Counts only: entity names are instance data and stay out of logs.
                logger.warning(
                    "tier3_answer_faithfulness_contradiction",
                    namespace=namespace,
                    contradicting_count=len(faithfulness.contradicting_entities or ()),
                    violation_count=len(all_warnings),
                )
        except Exception as e:  # service boundary: faithfulness check never breaks a query
            logger.warning("tier3_answer_faithfulness_error", namespace=namespace, error=type(e).__name__)
        trace.record(
            StepId.SHACL_VALIDATE,
            outcome.status,
            duration_ms,
            detail=detail,
            tool_used="pyshacl",
            conformance_warnings=warnings or None,
        )
        self._emit_shacl_metrics(outcome.skip_reason, namespace, len(all_warnings), duration_ms)
        if all_warnings:
            shape_counts: dict[str, int] = {}
            for w in all_warnings:
                shape_counts[w["shape"]] = shape_counts.get(w["shape"], 0) + 1
            logger.info(
                "shacl_violations",
                namespace=namespace,
                ontology_version=version,
                violation_count=len(all_warnings),
                source="tier3-graph",
                shape_counts=shape_counts,
                duration_ms=duration_ms,
            )

    async def guard_unvalidated_answer(
        self,
        response: InvokeResponse,
        options: dict | None,
        namespace: str,
        trace: TraceCollector,
    ) -> InvokeResponse:
        """Record that an EvaluateMetrics answer was not validated; withhold it under blocking.

        Graph Tier 1 and structured requests answer through the metric engine.
        Their rows are metric values keyed by metric and segment names, which do
        not map through the R2RML mapping, so the published shapes cannot be
        applied. The answer gets a ``path_not_validated`` skip, and when blocking
        is in effect with the fail-closed policy on, its rows and the summary
        that quotes them are withheld. A namespace with no published rules has
        nothing to check against: ``no_shapes`` is recorded and the rows are kept.
        """
        result = response.result
        rows = result.result_rows or []
        if self._shacl_validator is None or not rows:
            return response
        reason = SkipReason.PATH_NOT_VALIDATED if self._shacl_validation_enabled else SkipReason.DISABLED
        if reason is SkipReason.PATH_NOT_VALIDATED and not await self._namespace_has_shapes(namespace, None):
            reason = SkipReason.NO_SHAPES
        self._record_shacl_skip(trace, rows, reason, 0)
        self._emit_shacl_metrics(reason, namespace, 0, 0)
        update: dict = {}
        if reason is SkipReason.PATH_NOT_VALIDATED and self._resolve_blocking(options or {}, self._shacl_blocking):
            kept = self._apply_shacl_blocking(rows, ValidationOutcome.skip(reason), namespace=namespace, trace=trace)
            if not kept:
                update = {"result_rows": [], "synthesized_answer": _UNVALIDATED_ANSWER_WITHHELD}
        update["trace"] = trace.steps
        return response.model_copy(update={"result": result.model_copy(update=update)})

    async def _namespace_has_shapes(self, namespace: str, ontology_version: str | None) -> bool:
        """Whether the namespace has published rules, for the paths that withhold without validating.

        Fails closed for blocking: an error or a slow read counts as "has rules",
        so an unknown answer never lets unverified rows through.
        """
        if self._shacl_validator is None:
            return False
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    self._shacl_validator.has_shapes, namespace, _shacl_artifact_version(ontology_version)
                ),
                timeout=float(self._shacl_timeout_s),
            )
        except Exception as e:  # noqa: BLE001 - see the docstring
            logger.warning("shacl_has_shapes_probe_failed", namespace=namespace, error=type(e).__name__)
            return True

    def _release_permit_when_done(self, cfut: concurrent.futures.Future) -> None:
        """Release the SHACL permit once ``cfut`` really finishes, on the loop thread.

        The done-callback runs on the worker thread, and ``asyncio.Semaphore``
        is not thread-safe, so the release is handed to the loop.
        """
        loop = asyncio.get_running_loop()

        def _done(_f: concurrent.futures.Future) -> None:
            # the loop is gone at shutdown; there is no one left to give the permit to
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._shacl_semaphore.release)

        cfut.add_done_callback(_done)

    def _get_shacl_executor(self) -> ThreadPoolExecutor:
        """Lazily create the dedicated bounded SHACL executor.

        ``max_workers`` is clamped to >= 1: a misconfigured 0 (only reachable via
        direct construction — ``load_config`` clamps to [1,32]) would otherwise
        raise ``ValueError`` and turn this informational feature into a 500.
        """
        if self._shacl_executor is None:
            self._shacl_executor = ThreadPoolExecutor(
                max_workers=max(1, self._shacl_executor_workers),
                thread_name_prefix="shacl",
            )
        return self._shacl_executor

    def _graph_skip(self, trace: TraceCollector, namespace: str, reason: SkipReason, duration_ms: int) -> None:
        """Record a Tier-3 graph-check skip on the trace and in the metrics, together."""
        self._record_shacl_skip(trace, [], reason, duration_ms)
        self._emit_shacl_metrics(reason, namespace, 0, duration_ms)

    def _record_shacl_skip(
        self,
        trace: TraceCollector,
        rows: list[dict],
        reason: SkipReason,
        duration_ms: int,
        extra: dict | None = None,
    ) -> None:
        """Record a ``shacl_validate`` trace step for an early/failed skip.

        Counts are 0 — an early-exit skip (disabled/row_cap/timeout/saturated)
        ran no shapes — but the keys are always present so the UI sees a stable
        detail schema. ``extra`` carries reason-specific detail (e.g. the row-cap
        numbers) so the UI can show an exact message.
        """
        detail: dict = {
            "rowsValidated": len(rows),
            "violationCount": 0,
            "constraintsChecked": 0,
            "rulesChecked": 0,
            "shapesEvaluated": 0,
            "shapesWithViolations": 0,
            "violationsByGroup": [],
            "skipReason": reason.value,
        }
        if extra:
            detail.update(extra)
        trace.record(
            StepId.SHACL_VALIDATE,
            "skipped",
            duration_ms,
            detail=detail,
            tool_used="pyshacl",
        )

    def _emit_shacl_metrics(
        self,
        reason: SkipReason | None,
        namespace: str,
        violation_count: int,
        duration_ms: int,
    ) -> None:
        """Emit EMF metrics; no-op when no metrics sink is wired."""
        if self._shacl_metrics is None:
            return
        try:
            self._shacl_metrics.emit(
                reason=reason.value if reason is not None else "success",
                namespace=namespace,
                violation_count=violation_count,
                duration_ms=duration_ms,
            )
        except Exception as e:  # metrics must never break a query
            logger.debug("shacl_metrics_emit_failed", error=str(e)[:120])

    @staticmethod
    def _resolve_blocking(options: dict, default: bool) -> bool:
        """Per-request blocking decision, TIGHTEN-ONLY.

        A request may turn blocking ON but may NOT turn it OFF below the service
        default: effective = ``default OR (options['shaclBlocking'] is True)``. An
        absent/``None`` option leaves the default untouched.
        """
        if options and options.get("shaclBlocking") is True:
            return True
        return default

    @staticmethod
    def _resolve_explain(options: dict | None) -> bool:
        """Per-request opt-in for the SHACL denial-explanation enrichment.

        Off by default (it adds an LLM call); enabled only when a request sets
        ``options['explainViolations']`` truthy. There is no service-level
        default — the enrichment is strictly per-request to bound LLM cost.
        """
        return bool(options and "explainViolations" in options and options["explainViolations"])

    def _apply_shacl_blocking(
        self,
        rows: list[dict],
        outcome: ValidationOutcome | None,
        *,
        namespace: str,
        trace: TraceCollector,
    ) -> list[dict]:
        """Return ``rows`` minus those carrying a conformance violation.

        Rows are dropped ONLY when validation actually ran (not skipped) and there
        is at least one warning for the row. Withheld rows are recorded on a
        ``shacl_blocking`` trace step; conforming rows always pass through. Works
        for any tier (operates on the row list, not a specific result dataclass).
        """
        if outcome is None:
            return rows
        # Skips that leave the rows unverified: errors, the row/work caps and the
        # Deep Reasoning switch. Under blocking these withhold the batch.
        unverified = {*UNVERIFIED_SKIP_REASONS, SkipReason.DR_VALIDATION_DISABLED}
        # A partial run (some rules ran, others errored, timed out or hit a cap)
        # is treated like a skip: the unverified rules may have flagged rows.
        if not outcome.skipped and outcome.skip_reason in unverified and self._shacl_block_on_skip:
            outcome = ValidationOutcome.skip(outcome.skip_reason)
        # Fail closed: validation did not verify these rows. When the skip leaves
        # them unverified (an error, a row/work cap, or the Deep Reasoning switch)
        # AND the fail-closed policy is on, withhold the WHOLE batch and surface a
        # visible warning on the trace — "couldn't verify" must not become
        # "allowed". Benign skips (no_shapes / pruned / empty / disabled /
        # graph_validation_disabled / guardrail_blocked) keep passing rows
        # through: there is nothing to block against.
        if outcome.skipped:
            is_error_skip = outcome.skip_reason in unverified
            if is_error_skip and self._shacl_block_on_skip:
                trace.record(
                    StepId.SHACL_BLOCKING,
                    "success",
                    0,
                    detail={
                        "blocking": True,
                        "failClosedOnSkip": True,
                        "skipReason": outcome.reason,
                        "rowsWithheld": len(rows),
                        "rowsReturned": 0,
                        "warning": (
                            "Rules could not be verified "
                            f"({outcome.reason}); all results withheld "
                            "because blocking mode requires verification."
                        ),
                    },
                    tool_used="pyshacl",
                )
                logger.warning(
                    "shacl_blocking_fail_closed_on_skip",
                    namespace=namespace,
                    skip_reason=outcome.reason,
                    rows_withheld=len(rows),
                )
                return []
            # Benign skip, load-shed cap, or policy explicitly set to fail-open:
            # pass rows through unchanged (legacy behaviour).
            return rows
        if not outcome.warnings:
            return rows

        block_start = time.perf_counter()
        blocked_rows = {w.row for w in outcome.warnings}
        if not blocked_rows:
            return rows

        kept = [r for i, r in enumerate(rows) if i not in blocked_rows]
        trace.record(
            StepId.SHACL_BLOCKING,
            "success",
            int((time.perf_counter() - block_start) * 1000),
            detail={
                "blocking": True,
                "rowsWithheld": len(blocked_rows),
                "rowsReturned": len(kept),
            },
            tool_used="pyshacl",
        )
        logger.info(
            "shacl_blocking_withheld_rows",
            namespace=namespace,
            rows_withheld=len(blocked_rows),
            rows_returned=len(kept),
        )
        return kept

    def _collect_metric_context(self, trace: TraceCollector) -> list[dict] | None:
        # Placeholder: intended to harvest metric definitions surfaced during a
        # Tier-1 miss and pass them to Tier 3 as catalog_summary. Not yet
        # implemented — always None today (Tier 3 simply gets no catalog summary).
        # TODO(serve): populate from the Tier-1 trace when catalog grounding lands.
        return None

    def _is_deep_reasoning_engaged(self, options: dict) -> bool:
        """Whether the deep-reasoning execution path should handle this request.

        Mode is the per-request execution policy, orthogonal to the tier cascade.
        The request field is ``options.mode``. Precedence: request wins over the
        deployment default (``config.tier3_strategy``).

        * ``"deep-reasoning"`` → engage the loop (unless no retriever was built).
        * ``"standard"`` → explicit OPT-OUT, even under a deep-reasoning default.
        * absent        → follow the deployment default, which ships as standard
          (``TIER3_STRATEGY=lexical-baseline``); deep reasoning is opt-in.

        ``False`` when no deep-reasoning retriever is configured, regardless of mode.
        """
        request_mode = options.get("mode")
        deployment_default = Mode.DEEP_REASONING if self._tier3_deep_reasoning_default else Mode.STANDARD
        resolved, _ = resolve_mode(
            request_mode,
            deployment_default=deployment_default,
            deep_reasoning_available=self._agentic_retriever is not None,
        )
        return resolved is Mode.DEEP_REASONING

    async def _run_tier3(
        self,
        query: str,
        namespace: str,
        trace: TraceCollector,
        *,
        profile: dict | None = None,
        tier2_sparql: str | None = None,
        metric_definitions: list[dict] | None = None,
        embedding: list[float] | None = None,
        on_token: Callable[[str], Awaitable[None]] | None = None,
        conversation_history: list[dict[str, str]] | None = None,
        options: dict | None = None,
        model_id: str | None = None,
        seed_embedding: list[float] | None = None,
        has_structured_source: bool = True,
        has_unstructured_source: bool = True,
        deadline: Deadline | None = None,
        force_deep_reasoning: bool = False,
        force_standard: bool = False,
        exhaustive: bool = False,
        withheld_metrics: frozenset[str] = frozenset(),
    ) -> InvokeResponse:
        # options.includeSupporting=False omits supportingContent from the response
        # (default True). Tier 3 still retrieves and synthesizes over the chunks;
        # only the response payload drops them. Checked `is not False` so any other
        # value (absent, None, True) keeps the chunks — the Smithy/REST default.
        include_supporting = (options or {}).get("includeSupporting") is not False

        # A caller whose grant declares allowedMetrics sees only the metrics it permits in the catalog, and no
        # governed metric through graph traversal.
        allowed_metrics = (profile or {}).get("allowedMetrics")
        hidden: dict[str, bool] = {}
        if allowed_metrics is not None:
            hidden = {"hide_governed": True}
            metric_definitions = [
                m
                for m in metric_definitions or []
                if m.get("metric_id") in allowed_metrics or m.get("name") in allowed_metrics
            ] or None

        # Deep-reasoning Tier-3 path (opt-in). Engaged per-request via
        # options.mode=="deep-reasoning" or as the deployment default. Returns the
        # same Tier3Result contract, so the assembler tail below is shared. When
        # not engaged, fall through to the existing hand-rolled / lexical path.
        #
        # The routed path overrides the mode selector: ``force_deep_reasoning``
        # runs the loop for an AGENTIC plan or an empty-answer fallback, and
        # ``force_standard`` keeps a SINGLE_TIER knowledge plan on the standard
        # path even when the deployment default is deep reasoning. The loop still
        # needs a retriever, so a forced request with none falls to standard. With
        # both flags False (every cascade caller) this is byte-for-byte the old
        # ``_is_deep_reasoning_engaged`` gate.
        engage_deep_reasoning = (
            self._agentic_retriever is not None
            and not force_standard
            and (force_deep_reasoning or self._is_deep_reasoning_engaged(options or {}))
        )
        if engage_deep_reasoning:
            # Agentic SHACL hook, consistent with Standard-mode Tier-2. Bind
            # namespace + the SAME per-request blocking / explain decisions Tier-2
            # uses (_resolve_blocking honours options.shaclBlocking over the
            # self._shacl_blocking deployment default; _resolve_explain honours
            # options.explainViolations). Always validates + records a
            # shacl_validate step (informational); when blocking is on it withholds
            # flagged rows via _apply_shacl_blocking and returns the KEPT rows so the
            # controller drops them before synthesis (row-level, matching Tier-2).
            # Returns None when nothing was withheld. No validator wired → None → the
            # controller skips the hook entirely. Per-tool ontology_version arrives
            # from each structured result.
            shacl_hook: ShaclHook | None = None
            # DR row-check switch (default on). When off, no hook is wired, so Deep
            # Reasoning neither emits conformanceWarnings nor withholds rows; DR
            # reasoning itself keeps running. Record a benign skip so the trace shows
            # the row check was gated rather than silently absent. The graph check
            # below has its own switch.
            dr_off = self._shacl_validator is not None and not self._shacl_dr_validation_enabled
            if dr_off and not await self._namespace_has_shapes(namespace, None):
                # No published rules: nothing the switched-off check would have caught.
                self._graph_skip(trace, namespace, SkipReason.NO_SHAPES, 0)
            elif dr_off:
                self._graph_skip(trace, namespace, SkipReason.DR_VALIDATION_DISABLED, 0)
                # Under blocking, rows Deep Reasoning could not have checked are
                # withheld: blocking never passes rows it did not verify.
                if self._resolve_blocking(options or {}, self._shacl_blocking):

                    async def _withhold_unchecked(
                        rows: list[dict],
                        columns: list[str],
                        ontology_version: str,
                        hook_trace: TraceCollector,
                    ) -> list[dict] | None:
                        kept = self._apply_shacl_blocking(
                            rows,
                            ValidationOutcome.skip(SkipReason.DR_VALIDATION_DISABLED),
                            namespace=namespace,
                            trace=hook_trace,
                        )
                        return kept if len(kept) != len(rows) else None

                    shacl_hook = _withhold_unchecked
            if self._shacl_validator is not None and self._shacl_dr_validation_enabled:
                _shacl_blocking = self._resolve_blocking(options or {}, self._shacl_blocking)
                _shacl_explain = self._resolve_explain(options)

                async def _shacl_hook(
                    rows: list[dict],
                    columns: list[str],
                    ontology_version: str,
                    hook_trace: TraceCollector,
                ) -> list[dict] | None:
                    # The row-count circuit breaker, per-call timeout, and bounded
                    # executor all live inside _run_shacl_validation, so the Tier-3
                    # per-sub-result path inherits the same fail-open bounds as the
                    # Standard Tier-2 row path (a sub-result above
                    # SHACL_MAX_VALIDATION_ROWS skips with SkipReason.ROW_CAP before
                    # an RDF graph is built). See test_tier3_shacl_hook_row_cap.
                    try:
                        outcome = await self._run_shacl_validation(
                            rows=rows,
                            columns=columns,
                            namespace=namespace,
                            ontology_version=ontology_version or None,
                            trace=hook_trace,
                            explain=_shacl_explain,
                            deadline=deadline,
                        )
                    except Exception as e:  # the controller would pass the rows on unchecked
                        logger.warning("agentic_shacl_hook_error", namespace=namespace, error=type(e).__name__)
                        if not _shacl_blocking:
                            return None
                        outcome = ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)
                    if not _shacl_blocking:
                        return None
                    kept = self._apply_shacl_blocking(
                        rows,
                        outcome,
                        namespace=namespace,
                        trace=hook_trace,
                    )
                    return kept if len(kept) != len(rows) else None

                shacl_hook = _shacl_hook

            tier3_result = await self._agentic_retriever.resolve(
                query,
                namespace,
                # The reasoning clock stops within the request's own deadline, not only its configured budget.
                deadline=deadline if deadline is not None else _REQUEST_DEADLINE.get(),
                embedding=embedding,
                tier2_sparql_hint=tier2_sparql,
                catalog_summary=metric_definitions,
                on_token=on_token,
                conversation_history=conversation_history,
                trace=trace,
                has_structured_source=has_structured_source,
                has_unstructured_source=has_unstructured_source,
                # Per-request tool ablation (benchmark/diagnostic lever): withhold
                # named tools from the planner on top of composition gating.
                exclude_tools=frozenset((options or {}).get("excludeTools") or ()),
                # Metrics Tier 1 declined for a qualifier: metric_lookup would drop it.
                withheld_metrics=withheld_metrics,
                # Without the profile, SQLFirewall/Cedar fail closed (no resolved
                # roles). options carries the row cap; model_id the per-request model.
                profile=profile,
                # Unset Deep Reasoning options take the measured recommended values.
                options=with_recommended_options(options),
                model_id=model_id,
                # The answer may name tables and columns only for a caller who may
                # see the generated SQL itself (includeDebugInfo + viewSource, the
                # query_used gate below).
                schema_visible=self._resolve_include_sql(options, namespace, profile),
                # Validate each structured sub-result's rows against SHACL shapes
                # (informational always; withholds flagged rows when blocking is on),
                # so Deep Reasoning gets the same rule-validation surface Standard
                # Tier-2 does.
                shacl_hook=shacl_hook,
                # The router's enumeration flag: diversify the final synthesis window
                # to one chunk per distinct document for a "for each / list every"
                # question. Only the routed AGENTIC dispatch sets it; fallbacks leave
                # it False.
                exhaustive=exhaustive,
            )
            # Tier-3 runtime SHACL: validate the namespace's typed instances
            # against published shapes and surface the DQ panel. Informational,
            # fail-open, records its own shacl_validate trace step.
            #
            # MUST run BEFORE assemble_tier3: the assembler snapshots trace.steps
            # into QueryResult.trace at build time, so a step recorded after
            # assembly never reaches the response. ontology_version=None resolves
            # to "latest" in the validator, as on the row path's call sites.
            await self._run_tier3_shacl_validation(
                namespace=namespace,
                ontology_version=None,
                trace=trace,
                explain=self._resolve_explain(options),
                synthesized_answer=tier3_result.synthesized_answer,
                deadline=deadline,
                guardrail_blocked=bool(tier3_result.guardrail_blocked),
                hide_governed=(profile or {}).get("allowedMetrics") is not None,
            )
            result = self._assembler.assemble_tier3(
                synthesized_answer=tier3_result.synthesized_answer,
                supporting_content=tier3_result.supporting_content if include_supporting else None,
                graph_context=tier3_result.graph_context,
                confidence=tier3_result.confidence,
                guardrail_blocked=tier3_result.guardrail_blocked,
                trace=trace,
                namespace=namespace,
                principal=display_principal(profile),
                degraded_sources=tier3_result.degraded_sources or None,
                model_id=model_id,
                partial=tier3_result.partial,
                # Label by mode, not tier: Deep Reasoning resolves at tier=3 but is
                # a distinct execution mode.
                execution_mode=Mode.DEEP_REASONING.value,
                # Return the SQL/SPARQL the agentic loop ran, same as Standard mode
                # does — gated by includeDebugInfo opt-in AND viewSource (SQL) /
                # viewOntology (SPARQL); see _resolve_include_sql/_resolve_include_sparql.
                query_used=tier3_result.query_used,
                sparql_generated=tier3_result.sparql_generated,
                include_sql=self._resolve_include_sql(options, namespace, profile),
                include_sparql=self._resolve_include_sparql(options, namespace, profile),
            )
            # Keep the free-form metadata["mode"] stamp for request logs / eval
            # attribution; execution_mode above is the field the console reads.
            result.metadata = {**(result.metadata or {}), "mode": Mode.DEEP_REASONING.value}
            result.mark_could_not_answer(tier3_result.could_not_answer)
            result.mark_insufficient_context(tier3_result.insufficient_context)
            return InvokeResponse(result=result)

        # A per-request options.retrieverStrategy overrides the deployment default
        # (None under hand-rolled). resolve_strategy lives in a graphrag-free module,
        # so importing it keeps the hand-rolled path sync-only.
        retriever_strategy = None
        resolved_metadata: dict[str, str] | None = None
        if self._knowledge_retriever.lexical_enabled:
            from .lexical.strategies import resolve_strategy

            request_value = (options or {}).get("retrieverStrategy")
            retriever_strategy = resolve_strategy(request_value, self._lexical_retriever_strategy)
            if retriever_strategy is not None:
                resolved_metadata = {"retrieverStrategy": str(retriever_strategy)}

        # Seed graph traversal from ontology-concept URIs matched to the query
        # embedding. This must run inside the Tier-3 path (not rely on Tier 2):
        # on tierOverride=3 Tier 2 is skipped, and for a structured-only namespace
        # the `embedding` arg above is None (vector-search self-skip) — but the
        # seed search needs the *query* embedding regardless, so it uses the
        # explicitly-threaded seed_embedding. Empty result → resolve() falls back
        # to the keyword branch (trace strategy=="keyword"), so this is fail-open.
        # A caller whose grant declares allowedMetrics gets no governed metric through the graph (seeds or traverse);
        # any other caller's calls are exactly as before.
        hidden = {"hide_governed": True} if (profile or {}).get("allowedMetrics") is not None else {}
        entity_uris = await self._resolve_seed_uris(seed_embedding, namespace, **hidden)

        tier3_result = await self._knowledge_retriever.resolve(
            query,
            namespace,
            embedding=embedding,
            entity_uris=entity_uris or None,
            tier2_sparql_hint=tier2_sparql,
            structured_data=None,
            catalog_summary=metric_definitions,
            on_token=on_token,
            conversation_history=conversation_history,
            trace=trace,
            # An exhaustive question uses the breadth vector path, not the lexical one.
            retriever_strategy=None if exhaustive else retriever_strategy,
            model_id=model_id,
            exhaustive=exhaustive,
            **hidden,
        )
        # Trace steps are recorded progressively inside knowledge_retriever.resolve()
        # via the trace collector callback. toolUsed annotation lives
        # at the retriever's record sites (opensearch/neptune/bedrock).

        # Tier-3 runtime SHACL: validate the namespace's typed instances against
        # published shapes and surface the DQ panel (violationsByGroup /
        # shapesEvaluated / optional annotation). Informational, fail-open,
        # records its own shacl_validate trace step. Runs on the lexical /
        # hand-rolled path (the Standard-mode Tier-3 the Playground drives).
        #
        # MUST run BEFORE assemble_tier3: the assembler snapshots trace.steps into
        # QueryResult.trace at build time, so a step recorded after assembly never
        # reaches the response (the DQ panel stayed empty live until this moved
        # up). ontology_version=None resolves to "latest" inside the validator,
        # matching the row path's _run_shacl_validation call sites.
        await self._run_tier3_shacl_validation(
            namespace=namespace,
            ontology_version=None,
            trace=trace,
            explain=self._resolve_explain(options),
            synthesized_answer=tier3_result.synthesized_answer,
            deadline=deadline,
            guardrail_blocked=bool(tier3_result.guardrail_blocked),
            hide_governed=(profile or {}).get("allowedMetrics") is not None,
        )

        result = self._assembler.assemble_tier3(
            synthesized_answer=tier3_result.synthesized_answer,
            supporting_content=tier3_result.supporting_content if include_supporting else None,
            graph_context=tier3_result.graph_context,
            confidence=tier3_result.confidence,
            guardrail_blocked=tier3_result.guardrail_blocked,
            trace=trace,
            namespace=namespace,
            principal=display_principal(profile),
            degraded_sources=tier3_result.degraded_sources or None,
            model_id=model_id,
        )
        # The Tier-2 SPARQL handed to synthesis as a hint can surface in the
        # answer; record it so a caller without viewOntology gets its IRIs redacted.
        result.with_raw_artifacts(query_used=None, sparql=tier2_sparql)

        # Surface the resolved strategy in response metadata so request logs and
        # eval runs attribute results to the strategy that produced them.
        if resolved_metadata is not None:
            result.metadata = {**(result.metadata or {}), **resolved_metadata}

        result.mark_could_not_answer(tier3_result.could_not_answer)
        result.mark_insufficient_context(tier3_result.insufficient_context)
        return InvokeResponse(result=result)


# The tags and parts of speech of the pinned English model (en_core_web_sm in pyproject.toml).
_WH_TAGS = frozenset({"WRB", "WP", "WDT", "WP$"})
_VERBAL_POS = frozenset({"VERB", "AUX"})


@cache
def _follow_up_cue(language: str) -> re.Pattern[str]:
    """The words of ``language``'s lexicon that mark a question as continuing the last one.

    An opening ("and big spenders?", "what about Denver?"; connectors may stack) or a closing ("big spenders too?").
    """
    cues = lexicon.load(language).follow_up_cues
    if missing := {"connector", "opening", "closing"} - cues.keys():
        raise ValueError(f"lexicon {language!r}: follow_up_cues.tsv has no rows for {sorted(missing)}")
    words = {
        role: "|".join(r"\s+".join(map(re.escape, lexicon.tokens(phrase, language))) for phrase in phrases)
        for role, phrases in cues.items()
    }
    return re.compile(
        rf"^\s*(?:(?:{words['connector']})[\s,]+)*(?:{words['connector']}|{words['opening']})\b"
        rf"|\b(?:{words['closing']})\s*[?.!]*\s*$",
        re.IGNORECASE,
    )


def _relative_clause(word: Token) -> Token | None:
    """The relative clause a wh-word opens ("the ones who spent"), or None.

    A clause that hangs on a verb or on "me" is no relative clause ("show me who spent"). The model reads "list
    which customers spent" as a clause of the noun "list", so a request or presentation word of the lexicon is no
    antecedent either.
    """
    lex = lexicon.active()
    labels = lexicon.dep_labels("relative_clause")
    return next(
        (
            clause
            for clause in (word.head, word.head.head)
            if clause.dep_ in labels
            and clause.head.pos_ not in _VERBAL_POS
            and clause.head.tag_ != "PRP"
            and clause.head.lower_ not in lex.request_verbs | lex.presentation_words
        ),
        None,
    )


def _asks_a_question(doc: Doc) -> bool:
    """Whether a wh-word of ``doc`` asks: one that opens a relative clause does not, and a clause opens with only one.

    A word that begins the question or follows a comma starts a clause of its own ("Also, how many ...?"), and a
    second wh-word of a clause asks ("customers who ordered what").
    """
    claimed: set[int] = set()
    for word in doc:
        if word.tag_ not in _WH_TAGS:
            continue
        clause = _relative_clause(word)
        if word.tag_ == "WRB" or word.i == 0 or doc[word.i - 1].is_punct or clause is None or clause.i in claimed:
            return True
        claimed.add(clause.i)
    return False


def _is_follow_up_fragment(asked: str) -> bool:
    """Whether ``asked`` is a fragment continuing the last question: a follow-up cue and no question word besides."""
    cue = _follow_up_cue(lexicon.active().language).search(asked)
    if cue is None:
        return False
    return not _asks_a_question(lexicon.nlp()((asked[: cue.start()] + " " + asked[cue.end() :]).strip()))


def _retry_as_asked(outcome: RouteOutcome, asked: str) -> bool:
    """Whether Tier 1 should first read the question as typed: the router rewrote it from earlier turns.

    A question with a follow-up cue ("and big spenders?") leans on the earlier turn even when Tier 1
    matches its bare words, so its rewrite stands and there is no retry.
    """
    interpretation = outcome.interpretation
    return (
        interpretation is not None
        and interpretation.id == "follow_up"
        and outcome.query != asked
        and not _is_follow_up_fragment(asked)
    )


def _tier1_outcome_label(result: InvokeResponse) -> routing_metrics.OutcomeLabel:
    """A Tier 1 answer's outcome: a metric, or confident-empty when it has no rows."""
    rows = result.result.result_rows or []
    return routing_metrics.OutcomeLabel.METRIC if rows else routing_metrics.OutcomeLabel.CONFIDENT_EMPTY
