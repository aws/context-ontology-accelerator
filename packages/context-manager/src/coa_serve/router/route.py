# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The routing pipeline as one component: ``Router.route`` picks a plan for an unpinned request.

``route()`` runs the prologue the design lays out, in order:

1. **Gather.** The metric matcher and the embedding run first, in parallel. In a
   mixed namespace the document search starts once both the matcher and the
   embedding have finished (it needs the embedding, and the fast-path check that
   gates it needs the matcher's verdict).
2. **Fast path.** One confident metric match and no relevant document send the
   request straight to Tier 1, firing no router LLM call (a documents-free
   namespace needs no document search at all).
3. Otherwise the concept and document searches run in parallel, then the one
   intent-classifier call; a split question gets per-part searches and
   ``check_relation`` before ``decide()``; ``reconcile()`` drops the tiers the
   per-tier preflight skipped.

``route()`` never raises for an expected state: a classifier failure, timeout or
unusable verdict comes back as a :class:`RouteOutcome` with ``router_error`` set,
and the orchestrator runs today's cascade for that request. It returns the plan,
the searches (with the document hits for reuse), the clarify policy, the query to
run (the most-likely meaning when a reply or an opt-out settles an ambiguous
question) and a :class:`RouteLog` (the routing record without the
execution-time ``outcome``, which the orchestrator fills in after the plan runs).

:class:`MetricMatcher` is the seam for the governed-metric matcher;
:class:`MetricResolverMatcher` is the implementation over today's
``MetricResolver``. Keeping every use behind the protocol lets a richer matcher
replace it without touching ``route()``.

Authorization is unchanged: the router only picks a plan. The grounding it builds
is access-filtered upstream (metrics by ``allowedMetrics``, concepts by
``tableAllowlist``, titles by the caller's own search), and every executed tier
still runs its own authorization and SQL firewall downstream.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Protocol

import structlog
from coa_common.constants import StructuredBackend

from .. import routing_metrics
from ..clients.base import VectorClient
from ..preflight.checks import Tier1Preflight, Tier2Preflight, Tier3Preflight, TierDecision
from ..tier1.governed import metric_name_allowed
from ..tier3.vector_retriever import VectorRetriever
from .clarify import ClarifyPolicy, clarify_policy, follow_up_meaning, most_likely_meaning
from .classifier import Grounding, IntentClassifier
from .concepts import find_concepts
from .decide import DOC_SIGNAL_STANDOUT_MARGIN, decide, reconcile
from .documents import find_documents
from .relation import PartMatches, check_relation, find_part_matches
from .types import (
    ClarificationOption,
    ConceptMatches,
    DocumentMatches,
    ExecutionPlan,
    Operation,
    PlanKind,
    QueryIntent,
    QuestionPart,
    Relation,
    RelationEvidence,
    RouterFlags,
    Tier,
    normalize_term,
)

if TYPE_CHECKING:
    from coa_common.guardrail_screener import GuardrailScreener

    from ..clients.sources_registry import SourceComposition
    from ..tier1.metric_resolver import MetricResolver
    from ..trace import TraceCollector

logger = structlog.get_logger(__name__)

# How many governed metrics (names and recognisable forms) ground the classifier.
_MAX_GROUNDING_METRICS = 20


@dataclass(frozen=True)
class MetricMatchResult:
    """What the metric matcher found for a question.

    ``confident`` with ``metrics`` of length one is Tier 1's own fast-path rule.
    ``grounding`` is the names the classifier is shown, matched ones first and
    already filtered by the caller's ``allowedMetrics``.
    """

    confident: bool = False
    metrics: tuple[str, ...] = ()
    grounding: tuple[str, ...] = ()


class MetricMatcher(Protocol):
    """Matches a question to the namespace's governed metrics before routing.

    The seam for the governed-metric matcher: the router depends only on this
    interface, so the implementation can be replaced without touching ``route()``.
    Implementations never raise into the router.
    """

    async def match(
        self, query: str, namespace: str, *, options: Mapping[str, Any], profile: Mapping[str, Any] | None
    ) -> MetricMatchResult:
        """Match the whole question: the fast-path verdict and the classifier grounding."""
        ...

    async def match_part(self, text: str, namespace: str, *, profile: Mapping[str, Any] | None) -> tuple[str, ...]:
        """The governed metrics one part of a split question matches, for the relation check."""
        ...


class MetricResolverMatcher:
    """A :class:`MetricMatcher` over today's ``MetricResolver`` (the current implementation).

    ``match`` applies Tier 1's confident-single rule (``found``, one match, no
    residual — with the ``options.dimensions`` exemption, since a request that
    carries dimensions has expressed its qualifier through the supported channel,
    exactly as ``Orchestrator._unhandled_qualifier`` reads it). A metric outside the
    caller's ``allowedMetrics`` is no match, as an unknown name is: a fast path for it
    would tell the caller it exists. The grounding is filtered too, so no name the
    caller cannot access reaches the classifier prompt.
    """

    def __init__(self, resolver: MetricResolver) -> None:
        """Bind the Tier 1 metric resolver the adapter reads."""
        self._resolver = resolver

    async def match(
        self, query: str, namespace: str, *, options: Mapping[str, Any], profile: Mapping[str, Any] | None
    ) -> MetricMatchResult:
        """The fast-path verdict for the whole question, plus the access-filtered grounding."""
        grounding = await self._grounding(namespace, profile)
        unmatched = MetricMatchResult(grounding=_matched_first((), grounding))
        try:
            match = await self._resolver.match(query, namespace)
        except Exception as exc:  # noqa: BLE001 — a matcher failure must not block routing
            logger.warning(
                "metric_matcher_match_failed", namespace=namespace, error_type=type(exc).__name__, exc_info=True
            )
            return unmatched
        if not match.found:
            return unmatched
        if not metric_name_allowed(match.metric_id, match.metric_name, profile):
            # Server-side only: the response must not tell the caller a metric outside its grant exists.
            logger.info("metric_fast_path_denied_by_grant", namespace=namespace, metric_id=match.metric_id)
            return unmatched
        has_dimensions = bool(options.get("dimensions"))
        confident = match.match_count == 1 and (not match.residual or has_dimensions)
        metrics = (match.metric_name,) if match.metric_name else ()
        return MetricMatchResult(confident=confident, metrics=metrics, grounding=_matched_first(metrics, grounding))

    async def match_part(self, text: str, namespace: str, *, profile: Mapping[str, Any] | None) -> tuple[str, ...]:
        """The governed metric this part matches, filtered by the caller's grant (empty when none)."""
        try:
            match = await self._resolver.match(text, namespace)
        except Exception as exc:  # noqa: BLE001 — a matcher failure must not block routing
            logger.warning(
                "metric_matcher_part_failed", namespace=namespace, error_type=type(exc).__name__, exc_info=True
            )
            return ()
        if not match.found or not match.metric_name:
            return ()
        if not metric_name_allowed(match.metric_id, match.metric_name, profile):
            return ()
        return (match.metric_name,)

    async def _grounding(self, namespace: str, profile: Mapping[str, Any] | None) -> tuple[str, ...]:
        """The namespace's metric names the caller's ``allowedMetrics`` permits.

        ``list_loaded`` loads the namespace first when the cache has not read it,
        so the first question to a namespace is grounded too. Its compact summary
        carries each metric's name and display name but no synonyms; the real
        matcher adds synonyms, which is why every use stays behind the protocol.
        """
        try:
            metrics = await self._resolver.list_loaded(namespace)
        except Exception as exc:  # noqa: BLE001 — no grounding means an ungrounded classifier, never a failure
            logger.warning(
                "metric_matcher_grounding_failed", namespace=namespace, error_type=type(exc).__name__, exc_info=True
            )
            return ()
        names: list[str] = []
        for metric in metrics:
            if not metric_name_allowed(metric.get("metric_id"), metric.get("name"), profile):
                continue
            for candidate in (metric.get("name"), metric.get("display_name")):
                name = " ".join((candidate or "").split())
                if name:
                    names.append(name)
        return tuple(dict.fromkeys(names))


def _matched_first(matched: Sequence[str], grounding: Sequence[str]) -> tuple[str, ...]:
    """``grounding`` reordered with the matched metrics first, capped.

    A matched metric the grant hides is not in ``grounding``, so it is never added
    here: the classifier is only ever shown names the caller may access.
    """
    keys = {normalize_term(m) for m in matched}
    first = [g for g in grounding if normalize_term(g) in keys]
    rest = [g for g in grounding if normalize_term(g) not in keys]
    return tuple(first + rest)[:_MAX_GROUNDING_METRICS]


@dataclass(frozen=True)
class PartLog:
    """One part's routing signals for the route log (no part text — query text is not logged)."""

    index: int
    tiers: tuple[Tier, ...] = ()
    metrics: tuple[str, ...] = ()
    concepts: tuple[str, ...] = ()


@dataclass(frozen=True)
class RouteLog:
    """The ``ROUTING_SELECT`` record for one unpinned request.

    It carries the routing-time fields. The execution-time ``outcome`` (which tier
    answered, ``confident-empty``, an empty-answer or execution-error fallback) and
    a task/compound ``task_id`` are added by the orchestrator once the plan has
    run. The question text is never recorded, so parts are logged by index.
    """

    plan_type: PlanKind | None = None
    tiers: tuple[Tier, ...] = ()
    intent_tiers: tuple[Tier, ...] = ()
    operation: Operation | None = None
    complex: bool = False
    exhaustive: bool = False
    ambiguous: bool = False
    relation: Relation | None = None
    relation_overturned: RelationEvidence | None = None
    parts: tuple[PartLog, ...] = ()
    concepts: tuple[str, ...] = ()
    relevant_docs: bool = False
    top_score: float | None = None
    entities_kept: tuple[str, ...] = ()
    reconcile_dropped: tuple[Tier, ...] = ()
    fast_path: bool = False
    router_error: bool = False


@dataclass(frozen=True)
class RouteOutcome:
    """Everything the orchestrator needs to execute a routed request.

    ``plan`` is ``None`` only when ``router_error`` is set: the orchestrator reads
    ``router_error`` first and runs today's cascade, ignoring the rest. ``intent``
    is ``None`` on the fast path and on a router error. ``query`` is the question to
    run — the most-likely meaning when a reply or an opt-out settles an ambiguous
    question, otherwise the original question. ``interpretation`` is the meaning
    that was chosen, if any, so the orchestrator can add the answer's "answered
    as" note.
    """

    plan: ExecutionPlan | None
    log: RouteLog
    concepts: ConceptMatches = field(default_factory=ConceptMatches)
    documents: DocumentMatches = field(default_factory=DocumentMatches)
    policy: ClarifyPolicy = field(default_factory=ClarifyPolicy)
    query: str = ""
    intent: QueryIntent | None = None
    interpretation: ClarificationOption | None = None
    # The grounding the classifier was given (metrics, concepts, document titles,
    # source composition, history). ``None`` on the fast path and on a router error.
    # The task orchestrator reuses it to ground ``TaskPlanner.decompose`` rather than
    # rebuilding it, so the planner sees the same namespace context the router did.
    grounding: Grounding | None = None
    # The question embedding computed once in ``route()`` (LLD Decision 8). The
    # orchestrator reuses it for the executed tier (Tier 2 class retrieval, Tier 3
    # vector search, deep reasoning) rather than embedding again; ``None`` when the
    # embedding call failed, which the tiers already handle as a degraded search.
    embedding: list[float] | None = None
    fast_path: bool = False
    router_error: bool = False


def _allowed_tiers(composition: SourceComposition) -> tuple[Tier, ...]:
    """The tiers the namespace can serve, from its source composition (for ``decide()``).

    Mirrors ``TierGating.from_composition`` (orchestrator.py): Tier 1 needs a SQL
    backend, Tier 2 any structured backend, Tier 3 always runs (graph traversal and
    synthesis work without a documents source). Duplicated here rather than imported
    to avoid a router -> orchestrator import cycle.
    """
    backends = composition.structured_backends or frozenset()
    tiers: list[Tier] = []
    if StructuredBackend.SQL in backends:
        tiers.append(Tier.METRIC)
    if backends:
        tiers.append(Tier.STRUCTURED)
    tiers.append(Tier.KNOWLEDGE)
    return tuple(tiers)


class Router:
    """The routing pipeline, unit-testable with no orchestrator.

    The components (embedding, matcher, searches, classifier and the per-tier
    preflights) are injected once; ``route()`` takes only what varies per request.
    The whole question is embedded once in ``route()`` and reused by the concept
    and document searches and by the Tier 2 preflight (LLD Decision 8). A
    non-fast-path request makes exactly one router LLM call, the intent classifier.
    A split question embeds each part again for the per-part concept and document
    searches.
    """

    def __init__(
        self,
        *,
        embed: Callable[[str], Awaitable[list[float]]],
        matcher: MetricMatcher,
        classifier: IntentClassifier,
        tier1_preflight: Tier1Preflight,
        tier2_preflight: Tier2Preflight,
        tier3_preflight: Tier3Preflight,
        doc_min_score: float,
        doc_standout_margin: float = DOC_SIGNAL_STANDOUT_MARGIN,
        vector_client: VectorClient | None = None,
        ontology_index: str | None = None,
        document_retriever: VectorRetriever | None = None,
        screener: GuardrailScreener | None = None,
        embed_model: str | None = None,
        exhaustive_single_tier: bool = True,
    ) -> None:
        """Wire the router's components.

        Args:
            embed: Embeds a question; raises on failure (a failed embedding degrades
                the searches, it does not block routing).
            matcher: The governed-metric matcher (behind :class:`MetricMatcher`).
            classifier: The intent classifier (one router LLM call).
            tier1_preflight: Tier 1's per-tier preflight gate.
            tier2_preflight: Tier 2's per-tier preflight gate (reads the embedding).
            tier3_preflight: Tier 3's per-tier preflight gate (never skips the tier).
            doc_min_score: ``DOC_SIGNAL_MIN_SCORE`` for the document search.
            doc_standout_margin: ``DOC_SIGNAL_STANDOUT_MARGIN`` — how far the top
                relevant document must lead the next for a figure question to
                escalate to deep reasoning.
            vector_client: The ontology concept index client, or ``None``.
            ontology_index: The AOSS ontology concept index name, or ``None``.
            document_retriever: Tier 3's vector retriever for the document search.
            screener: The retrieval-guardrail screener for document titles; an
                unscreened title never reaches the classifier prompt.
            embed_model: The embedding model id, logged with the document scores.
            exhaustive_single_tier: ``EXHAUSTIVE_SINGLE_TIER`` (config.py), passed to ``decide()``.
        """
        self._embed = embed
        self._matcher = matcher
        self._classifier = classifier
        self._tier1_preflight = tier1_preflight
        self._tier2_preflight = tier2_preflight
        self._tier3_preflight = tier3_preflight
        self._doc_min_score = doc_min_score
        self._doc_standout_margin = doc_standout_margin
        self._exhaustive_single_tier = exhaustive_single_tier
        self._vector_client = vector_client
        self._ontology_index = ontology_index
        self._document_retriever = document_retriever
        self._screener = screener
        self._embed_model = embed_model

    async def route(
        self,
        query: str,
        namespace: str,
        *,
        composition: SourceComposition,
        trace: TraceCollector,
        profile: Mapping[str, Any] | None = None,
        options: Mapping[str, Any] | None = None,
        history: Sequence[str] = (),
        nested: bool = False,
        task_step: bool = False,
        allowed_tiers: tuple[Tier, ...] | None = None,
        planned_part: QuestionPart | None = None,
    ) -> RouteOutcome:
        """Pick a plan for one unpinned request.

        Args:
            query: The question as received.
            namespace: The target namespace.
            composition: The namespace's source composition.
            trace: The request trace, threaded into the Tier 2 preflight.
            profile: The caller's grant profile (``allowedMetrics``, ``tableAllowlist``).
            options: The request options (``dimensions``, ``allowClarification``,
                ``answersClarification``). Pins are already handled by the caller.
            history: The last conversation turns, pre-formatted for the classifier.
            nested: True for a compound part or a task sub-question; it is never
                split or clarified again, and a relevant document does not escalate
                it to deep reasoning. A nested leg is answered beside its siblings
                within one request budget, so a 60-110 s deep-reasoning run would
                outlast it; the figure-with-a-relevant-document rule is for a whole
                question only (the join still cites the other parts' documents).
            task_step: True for a task sub-question (a nested leg that also runs on
                the tier its plan names). It implies ``nested``, so it
                carries the same document-escalation exemption.
            allowed_tiers: The tiers the namespace can serve, from the
                orchestrator's tier gating; None derives them from ``composition``.
            planned_part: For a compound part, the parent question's classification
                of it. A nested part with one tier and an operation is planned from
                that verdict without a second classifier call; its preflights,
                gating, plan rules and authorization still run.
        """
        options = options or {}
        policy = clarify_policy(options)
        if composition.known_empty:
            # The namespace exists and has no source at all: nothing can answer, so no
            # model is called (an unknown composition is not this; it runs every tier).
            return RouteOutcome(
                plan=ExecutionPlan(kind=PlanKind.NO_SOURCE),
                log=RouteLog(plan_type=PlanKind.NO_SOURCE),
                policy=policy,
                query=query,
            )
        # The document search runs only in a namespace with BOTH sources (documents.py): a
        # figure can only be qualified by a document where both exist. A confident metric match
        # implies a SQL-backed source, so "no documents" here means a documents-free fast path.
        mixed = composition.has_structured_source and composition.has_unstructured_source

        # Gather: the matcher and the embedding run first, in parallel.
        match_task = asyncio.create_task(self._matcher.match(query, namespace, options=options, profile=profile))
        emb_task = asyncio.create_task(self._embed(query))
        match = await match_task
        try:
            embedding: list[float] | None = await emb_task
        except Exception as exc:  # noqa: BLE001 — a failed embedding degrades the searches, not routing
            logger.warning("router_embed_failed", namespace=namespace, error_type=type(exc).__name__, exc_info=True)
            embedding = None

        # The document search runs only in a mixed namespace and needs the embedding.
        doc_task = (
            asyncio.create_task(self._documents(embedding, namespace)) if mixed and embedding is not None else None
        )

        # Fast path: one confident metric and no relevant document -> Tier 1, no router LLM.
        # ``docs`` is the document result once known; ``doc_task`` is the search still running in the
        # background. The fast-path check below needs the result, so it awaits ``doc_task`` and sets
        # ``docs``; the classifier path does not, so when ``docs`` is still None it lets ``_searches``
        # gather the pending ``doc_task`` alongside the concept search (awaiting it earlier would
        # serialize the two). Exactly one of the two is ever live, so ``doc_task`` is never awaited twice.
        docs: DocumentMatches | None = None
        if match.confident and len(match.metrics) == 1:
            if doc_task is None:
                docs = self._empty_documents(mixed)
                if not mixed:
                    return self._fast_path(query, policy, docs, embedding)
                # Mixed namespace, but the embedding failed, so document relevance is unknown: do
                # not take the fast path. The classifier path lands on the same metric instead.
            else:
                docs = await doc_task
                if not docs.relevant_docs:
                    return self._fast_path(query, policy, docs, embedding)

        # Not the fast path: the concept and document searches run in parallel, then the classifier.
        concepts, docs = await self._searches(embedding, namespace, profile, doc_task, docs, mixed)
        grounding = Grounding(
            metrics=match.grounding,
            concepts=concepts,
            documents=docs,
            has_structured=composition.has_structured_source,
            has_documents=composition.has_unstructured_source,
            history=history,
        )
        if nested and planned_part is not None and len(planned_part.tiers) == 1 and planned_part.operation is not None:
            # The parent question's classification already gave this part its tier,
            # operation and complexity, so a second classifier call would repeat it.
            intent = QueryIntent(
                flags=RouterFlags(
                    tiers=planned_part.tiers, operation=planned_part.operation, complex=planned_part.complex
                )
            )
        else:
            classify_start = time.perf_counter()
            try:
                intent = await self._classifier.classify(
                    query, grounding, answering_clarification=policy.is_reply, reply_text=policy.reply_text
                )
            except Exception as exc:  # noqa: BLE001 — a router error falls the request back to the cascade
                routing_metrics.record_classifier(
                    (time.perf_counter() - classify_start) * 1000, failed=True, part=nested or task_step
                )
                logger.warning(
                    "router_classifier_failed", namespace=namespace, error_type=type(exc).__name__, exc_info=True
                )
                return self._router_error(query, policy, concepts, docs, embedding)
            routing_metrics.record_classifier(
                (time.perf_counter() - classify_start) * 1000, failed=False, part=nested or task_step
            )

        relation_evidence: RelationEvidence | None = None
        part_logs: tuple[PartLog, ...] = ()
        parts = intent.flags.parts
        # The per-part matches only feed the INDEPENDENT-relation check, which decides
        # only at the top level, so a nested or non-independent multi-part question
        # skips them (an embedding, two searches and a screen per part).
        if len(parts) > 1 and not nested and intent.flags.relation is Relation.INDEPENDENT:
            part_matches = await self._match_parts(parts, namespace, profile, mixed=mixed)
            relation_evidence = check_relation(part_matches, intent.entities)
            part_logs = tuple(
                PartLog(
                    index=i,
                    tiers=pm.part.tiers,
                    metrics=pm.metrics,
                    concepts=tuple(c.label for c in pm.concepts.concepts),
                )
                for i, pm in enumerate(part_matches)
            )
        elif len(parts) > 1:
            part_logs = tuple(PartLog(index=i, tiers=part.tiers) for i, part in enumerate(parts))

        decision = decide(
            concepts,
            docs,
            intent,
            allowed_tiers if allowed_tiers is not None else _allowed_tiers(composition),
            relation_evidence=relation_evidence,
            nested=nested,
            answering_clarification=policy.no_clarify,
            # A nested leg (a compound part or a task step) never escalates on a
            # relevant document: it is answered within its siblings' shared budget,
            # so a deep-reasoning run would outlast it (extended to
            # compound parts). ``task_step`` implies ``nested``; both are listed so
            # the exemption is explicit.
            escalate_on_documents=not (nested or task_step),
            doc_standout_margin=self._doc_standout_margin,
            has_documents=composition.has_unstructured_source,
            tables_only=composition.has_structured_source and not composition.has_unstructured_source,
            exhaustive_single_tier=self._exhaustive_single_tier,
        )
        runnable = await self._runnable_tiers(query, namespace, composition, embedding, trace)
        plan = reconcile(decision, runnable)

        interpretation = most_likely_meaning(intent, policy, query)
        if interpretation is None and history and not nested:
            # A follow-up that leans on an earlier turn ("and in 1997?") is rewritten
            # by the classifier to stand alone, because the tiers answer one question
            # and the SQL writer never sees the conversation.
            interpretation = follow_up_meaning(intent, query)
        query_to_run = interpretation.query if interpretation is not None else query
        if query_to_run != query:
            # The tiers answer the rewritten question, so they search with its
            # embedding, not the original ambiguous text's. A failed call leaves
            # None, which each tier handles by embedding the query itself.
            try:
                embedding = await self._embed(query_to_run)
            except Exception as exc:  # noqa: BLE001 — a failed embedding degrades the searches, not routing
                logger.warning("router_embed_failed", namespace=namespace, error_type=type(exc).__name__)
                embedding = None

        log = RouteLog(
            plan_type=plan.kind,
            tiers=plan.tiers,
            intent_tiers=intent.flags.tiers,
            operation=intent.flags.operation,
            complex=intent.flags.complex,
            exhaustive=intent.flags.exhaustive,
            ambiguous=intent.flags.ambiguous,
            relation=intent.flags.relation,
            relation_overturned=decision.relation_evidence,
            parts=part_logs,
            concepts=tuple(c.label for c in concepts.concepts),
            relevant_docs=docs.relevant_docs,
            top_score=docs.top_score,
            entities_kept=decision.entities,
            reconcile_dropped=plan.dropped_tiers,
        )
        return RouteOutcome(
            plan=plan,
            log=log,
            concepts=concepts,
            documents=docs,
            policy=policy,
            query=query_to_run,
            intent=intent,
            interpretation=interpretation,
            grounding=grounding,
            embedding=embedding,
        )

    async def _searches(
        self,
        embedding: list[float] | None,
        namespace: str,
        profile: Mapping[str, Any] | None,
        doc_task: asyncio.Task[DocumentMatches] | None,
        docs: DocumentMatches | None,
        mixed: bool,
    ) -> tuple[ConceptMatches, DocumentMatches]:
        """The concept and document searches for the classifier path, in parallel where both run."""
        concepts_coro = self._concepts(embedding, namespace, profile)
        if docs is not None:
            # The document search was already awaited for the fast-path check.
            return await concepts_coro, docs
        if doc_task is not None:
            concepts, documents = await asyncio.gather(concepts_coro, doc_task)
            return concepts, documents
        return await concepts_coro, self._empty_documents(mixed)

    async def _concepts(
        self, embedding: list[float] | None, namespace: str, profile: Mapping[str, Any] | None
    ) -> ConceptMatches:
        """The concept search, or a degraded result when there is no embedding to search with."""
        if embedding is None:
            return ConceptMatches(degraded=True)
        return await find_concepts(
            embedding, namespace, self._vector_client, ontology_index=self._ontology_index, profile=profile
        )

    async def _documents(self, embedding: list[float], namespace: str) -> DocumentMatches:
        """The document search, screened by the retrieval guardrail."""
        return await find_documents(
            embedding,
            namespace,
            self._document_retriever,
            min_score=self._doc_min_score,
            screener=self._screener,
            embed_model=self._embed_model,
        )

    def _empty_documents(self, mixed: bool) -> DocumentMatches:
        """The document result when no search ran: degraded in a mixed namespace whose embedding failed.

        A documents-free namespace genuinely has no relevant document, so its empty
        result is not degraded; a mixed namespace whose embedding failed could not
        check, so its result is degraded (the relation check then combines parts).
        """
        if mixed:
            return DocumentMatches.degraded_result(self._doc_min_score)
        return DocumentMatches(min_score=self._doc_min_score)

    async def _match_parts(
        self, parts: Sequence[Any], namespace: str, profile: Mapping[str, Any] | None, *, mixed: bool
    ) -> tuple[PartMatches, ...]:
        """Each part's own searches, with its matched metrics filled in from the matcher."""

        async def documents_for(embedding: list[float]) -> DocumentMatches:
            if not mixed:
                return DocumentMatches(min_score=self._doc_min_score)
            return await self._documents(embedding, namespace)

        metrics, matches = await asyncio.gather(
            asyncio.gather(*(self._matcher.match_part(p.text, namespace, profile=profile) for p in parts)),
            find_part_matches(
                parts,
                embed=self._embed,
                concepts_for=lambda emb: self._concepts(emb, namespace, profile),
                documents_for=documents_for,
            ),
        )
        return tuple(replace(pm, metrics=m) for pm, m in zip(matches, metrics, strict=True))

    async def _runnable_tiers(
        self,
        query: str,
        namespace: str,
        composition: SourceComposition,
        embedding: list[float] | None,
        trace: TraceCollector,
    ) -> tuple[Tier, ...]:
        """The tiers whose per-tier preflight did not return ``SKIP``, for ``reconcile()``.

        Tier 3 reads ``decide()``, which never skips the tier; its narrower
        ``vector_search()`` sub-step decision is not used here.
        """
        runnable: list[Tier] = []
        if self._tier1_preflight.decide(namespace, composition) is not TierDecision.SKIP:
            runnable.append(Tier.METRIC)
        tier2 = await self._tier2_preflight.decide(query, namespace, composition, embedding, trace=trace)
        if tier2 is not TierDecision.SKIP:
            runnable.append(Tier.STRUCTURED)
        if self._tier3_preflight.decide(composition, namespace) is not TierDecision.SKIP:
            runnable.append(Tier.KNOWLEDGE)
        return tuple(runnable)

    def _fast_path(
        self, query: str, policy: ClarifyPolicy, documents: DocumentMatches, embedding: list[float] | None
    ) -> RouteOutcome:
        """The Tier 1 fast path: no router LLM, no intent."""
        plan = ExecutionPlan(kind=PlanKind.SINGLE_TIER, tiers=(Tier.METRIC,))
        log = RouteLog(
            plan_type=PlanKind.SINGLE_TIER,
            tiers=(Tier.METRIC,),
            relevant_docs=documents.relevant_docs,
            top_score=documents.top_score,
            fast_path=True,
        )
        return RouteOutcome(
            plan=plan,
            log=log,
            documents=documents,
            policy=policy,
            query=query,
            embedding=embedding,
            fast_path=True,
        )

    def _router_error(
        self,
        query: str,
        policy: ClarifyPolicy,
        concepts: ConceptMatches,
        documents: DocumentMatches,
        embedding: list[float] | None,
    ) -> RouteOutcome:
        """A router error: no plan is chosen, so the orchestrator runs today's cascade."""
        return RouteOutcome(
            plan=None,
            log=RouteLog(router_error=True),
            concepts=concepts,
            documents=documents,
            policy=policy,
            query=query,
            embedding=embedding,
            router_error=True,
        )
