# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``decide()`` turns the router's signals into a plan; ``reconcile()`` drops skipped tiers.

``decide()`` asks four questions in order and stops at the first that applies:

- ASK: is it unclear? -> ``CLARIFY``
- SPLIT: is it several things? -> ``COMPOUND`` (unrelated parts) or ``TASK``
  (dependent steps that each need one tier)
- THINK: is it hard? -> ``AGENTIC`` (complex or causal, several tiers, a figure
  with a relevant document (not for a task step), or a multi-step question a
  task plan can't carry)
- ANSWER: otherwise -> ``SINGLE_TIER``, or ``NO_SOURCE`` when no tier fits

Nested sub-questions skip ASK and SPLIT. The last branches take whatever is
left, so every verdict reaches exactly one plan.

``reconcile()`` takes the set of tiers whose preflight did not return ``SKIP``
and drops the rest. The router does not import the preflight module: the wiring
step computes the runnable set from the per-tier decisions and passes it in.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import replace

from .types import (
    TIER_ORDER,
    ConceptMatches,
    DocumentMatches,
    ExecutionPlan,
    Operation,
    PlanKind,
    QueryIntent,
    QuestionPart,
    Relation,
    RelationEvidence,
    RouteDecision,
    RouterFlags,
    Tier,
    normalize_term,
)

_METRIC_OR_STRUCTURED = frozenset({Tier.METRIC, Tier.STRUCTURED})

# At most this many parts run as a compound plan, matching the task plan's cap on
# sub-questions (``TASK_MAX_SUB_QUESTIONS``); more go to deep reasoning as a whole.
COMPOUND_MAX_PARTS = 5

# A figure question escalates to deep reasoning only when ONE document stands out,
# not when a cluster of similar documents all clear the absolute threshold. In a
# dense namespace (one narrative document per record, say) every figure question
# retrieves topically similar documents that all clear ``DOC_SIGNAL_MIN_SCORE``, so
# the absolute score cannot tell a figure that needs a document's caveat from a
# diffuse topical match; the margin by which the best document leads the next one
# can. The value is specific to the embedding model, like ``DOC_SIGNAL_MIN_SCORE``,
# and needs the same in-domain recalibration. This is the fallback default; a
# deployment sets it through ``DOC_SIGNAL_STANDOUT_MARGIN`` (config.py), threaded
# in by ``decide()``.
DOC_SIGNAL_STANDOUT_MARGIN = 0.02


def _document_relevant(documents: DocumentMatches, standout_margin: float) -> bool:
    """Whether a single document stands out enough to qualify the figure.

    The one place ``decide()`` reads document relevance. The top hit must lead the
    SECOND hit that also clears ``DOC_SIGNAL_MIN_SCORE`` by ``standout_margin``; a
    lone hit above the minimum (every other hit below it) always qualifies, since
    nothing competes with it. Hits are not assumed sorted — ``DocumentMatches``
    does not enforce order — so they are ranked here before the top two relevant
    hits are compared: one document clearly about the figure, not a cluster of
    documents that merely share the topic.
    """
    if not documents.relevant_docs:
        return False
    min_score = documents.min_score
    ranked = sorted(documents.hits, key=lambda h: h.relevance_score, reverse=True)
    if min_score is not None:
        ranked = [h for h in ranked if h.relevance_score >= min_score]
    if len(ranked) < 2:
        return True
    return ranked[0].relevance_score - ranked[1].relevance_score >= standout_margin


def _validate_entities(entities: Iterable[str], concepts: ConceptMatches) -> tuple[str, ...]:
    """Keep only entities that resolve to a concept the concept search found in the caller's namespace.

    The concept search has already dropped concepts outside the caller's ``tableAllowlist``,
    so an entity kept here never names a resource the caller cannot access.
    """
    labels = {normalize_term(c.label) for c in concepts.concepts}
    return tuple(e for e in entities if normalize_term(e) in labels)


def _resolve_relation(
    intent: QueryIntent, evidence: RelationEvidence | None
) -> tuple[Relation, RelationEvidence | None]:
    """Return the parts' relation and, when the evidence overturned the classifier, that evidence.

    ``independent`` becomes ``combine`` when the parts share a subject.

    ``evidence`` comes from ``relation.check_relation`` over the parts' own
    searches. It only ever moves the relation towards ``combine``, so a real link
    between parts is never dropped. A missing relation counts as ``combine`` too,
    the classifier's rule when unsure.
    """
    relation = intent.flags.relation or Relation.COMBINE
    if relation is Relation.INDEPENDENT and evidence is not None:
        return Relation.COMBINE, evidence
    return relation, None


def decide(
    concepts: ConceptMatches,
    documents: DocumentMatches,
    intent: QueryIntent,
    allowed_tiers: Collection[Tier],
    *,
    relation_evidence: RelationEvidence | None = None,
    nested: bool = False,
    answering_clarification: bool = False,
    escalate_on_documents: bool = True,
    doc_standout_margin: float = DOC_SIGNAL_STANDOUT_MARGIN,
    has_documents: bool = False,
    tables_only: bool = False,
    exhaustive_single_tier: bool = True,
) -> RouteDecision:
    """Map the router's signals to one plan.

    Args:
        concepts: Ontology concepts nearest the question (``find_concepts``).
        documents: Whether a relevant document exists, and its hits (``find_documents``).
        intent: The classified intent (``IntentClassifier``).
        allowed_tiers: The tiers the namespace can serve (its source composition).
        relation_evidence: For a question with several parts, the shared subject
            ``relation.check_relation`` found between them, or ``None``.
        nested: True for a task-plan sub-question or a compound part; it is never
            split again, so compound/task/clarify do not re-apply.
        answering_clarification: True when the request may not be clarified: it
            replies to a clarification, or the caller opted out
            (``allowClarification: false``); pass ``ClarifyPolicy.no_clarify``.
            It is answered rather than clarified.
        escalate_on_documents: False for a task sub-question, which runs on the
            tier its plan names: a relevant document does not send it to deep
            reasoning, whose run would outlast the task's budget.
        doc_standout_margin: ``DOC_SIGNAL_STANDOUT_MARGIN`` — how far the top
            relevant document must lead the next relevant one for a figure
            question to escalate to deep reasoning.
        has_documents: Whether the namespace has a documents source. When the
            classifier names only tiers the namespace cannot serve, a namespace
            with documents attempts the question on its knowledge tier rather than
            returning ``NO_SOURCE`` (a figure or list a document could state is
            knowledge, LLD rev 16).
        tables_only: Whether the namespace has a structured source and no
            documents source. Its tables answer what it can answer: a part sent to
            documents goes to the tables, and a hard table question stays on Tier 2.
        exhaustive_single_tier: ``EXHAUSTIVE_SINGLE_TIER`` (config.py). On, an
            enumeration over documents stays on the single knowledge tier; off, it
            goes to deep reasoning.
    """
    flags = intent.flags
    if tables_only and Tier.STRUCTURED in allowed_tiers:
        # A namespace with tables and no documents answers every part from its
        # tables, so a part the classifier sent to documents goes to the tables.
        flags = replace(flags, parts=_parts_on_tables(flags.parts))
        intent = replace(intent, flags=flags)
    entities = _validate_entities(intent.entities, concepts)

    # ASK. Clarify only with something to ask: the parser drops a clarification with fewer
    # than two usable options, and such a question is routed on its likely meaning.
    if flags.ambiguous and intent.clarification is not None and not (nested or answering_clarification):
        return RouteDecision(
            kind=PlanKind.CLARIFY,
            clarification=intent.clarification,
            entities=entities,
            reasoning=intent.reasoning,
        )

    # SPLIT: unrelated parts are routed one by one; dependent single-tier steps become a task plan.
    relation, overturned = _resolve_relation(intent, relation_evidence)
    if len(flags.parts) > 1 and relation is Relation.INDEPENDENT and not nested:
        if len(flags.parts) > COMPOUND_MAX_PARTS:
            # Each part runs a full pipeline in parallel, so an unbounded list would
            # fan out into tens of model and query calls for one request: past the
            # cap, deep reasoning answers the question as a whole.
            return RouteDecision(kind=PlanKind.AGENTIC, entities=entities, reasoning=intent.reasoning)
        return RouteDecision(kind=PlanKind.COMPOUND, parts=flags.parts, entities=entities, reasoning=intent.reasoning)
    decision = _plan_whole(
        documents,
        intent,
        allowed_tiers,
        entities,
        relation,
        nested=nested,
        escalate_on_documents=escalate_on_documents,
        doc_standout_margin=doc_standout_margin,
        has_documents=has_documents,
        tables_only=tables_only,
        exhaustive_single_tier=exhaustive_single_tier,
    )
    # The evidence is kept on the decision, for the route log, only when it changed the verdict.
    return decision if overturned is None else replace(decision, relation_evidence=overturned)


def _plan_whole(
    documents: DocumentMatches,
    intent: QueryIntent,
    allowed_tiers: Collection[Tier],
    entities: tuple[str, ...],
    relation: Relation,
    *,
    nested: bool,
    escalate_on_documents: bool = True,
    doc_standout_margin: float = DOC_SIGNAL_STANDOUT_MARGIN,
    has_documents: bool = False,
    tables_only: bool = False,
    exhaustive_single_tier: bool = True,
) -> RouteDecision:
    """The plan for a question answered as one: task, deep reasoning, no source or one tier."""
    flags = intent.flags
    if flags.operation is Operation.MULTI_STEP and not nested:
        # A task plan needs at least two steps; zero or one part is just the question (THINK instead).
        is_task = len(flags.parts) >= 2 and _all_parts_single_tier(flags.parts) and _some_part_has_data(flags.parts)
        kind = PlanKind.TASK if is_task else PlanKind.AGENTIC
        return RouteDecision(kind=kind, parts=flags.parts, entities=entities, reasoning=intent.reasoning)

    if _is_hybrid(flags, allowed_tiers, nested=nested):
        # HYBRID: the database can filter the candidate rows (a make, a model, a
        # state, a year, a count) but the question narrows them by a condition the
        # classifier found only in report narrative, so it named BOTH "structured"
        # and "knowledge". Deep reasoning reads a handful of similar reports and so
        # under-counts an exhaustive set; the hybrid plan takes the structured
        # candidate set and checks each candidate's report, then aggregates in code.
        # A causal question is left to deep reasoning (the ``_is_hybrid`` guard), and
        # a multi-step chain was already handled above, so this is the set/aggregate
        # case. The two tiers are named in cascade order for the executor.
        return RouteDecision(
            kind=PlanKind.HYBRID,
            tiers=(Tier.STRUCTURED, Tier.KNOWLEDGE),
            entities=entities,
            predicates=flags.predicates,
            relation=relation,
            reasoning=intent.reasoning,
        )

    tiers = tuple(t for t in TIER_ORDER if t in flags.tiers and t in allowed_tiers)
    if nested and tiers == (Tier.KNOWLEDGE,) and tables_only and Tier.STRUCTURED in allowed_tiers:
        # A part or step on a namespace with tables and no documents: the tables answer it.
        tiers = (Tier.STRUCTURED,)

    # A nested leg (a task step or a compound part) shares its siblings' budget, so
    # a step that resolves to exactly one serveable tier is answered on that tier
    # rather than escalated to deep reasoning. An attribute-of-the-found-entity
    # lookup ("what is <entity>'s nationality") is a single-tier read the classifier
    # sometimes marks complex; a per-step deep-reasoning run (tens of seconds) would
    # outlast the whole task and time it out, which is why task plans whose second
    # step escalated per step ran out of time where the same question on one tier
    # answered in seconds. A causal ("why") step still needs reasoning, and a nested
    # multi_step step falls through to the hard-question branch below (it is never
    # re-split into another plan).
    if nested and len(tiers) == 1 and flags.operation not in (Operation.CAUSAL, Operation.MULTI_STEP):
        return RouteDecision(
            kind=PlanKind.SINGLE_TIER,
            tiers=tiers,
            entities=entities,
            predicates=flags.predicates,
            relation=relation,
            reasoning=intent.reasoning,
        )

    # A hard question on a namespace with tables and no documents is answered by
    # Tier 2, whose SQL agent explores the schema when the single-shot writer is
    # unsure: deep reasoning there has only the same SQL to work with, and it
    # returns prose without the result rows and the SQL behind them.
    if tables_only and tiers == (Tier.STRUCTURED,) and flags.operation not in (Operation.CAUSAL, Operation.MULTI_STEP):
        return RouteDecision(
            kind=PlanKind.SINGLE_TIER,
            tiers=tiers,
            entities=entities,
            predicates=flags.predicates,
            relation=relation,
            reasoning=intent.reasoning,
        )

    # THINK: hard questions go to deep reasoning.
    if flags.complex or flags.operation in (Operation.CAUSAL, Operation.MULTI_STEP):
        return RouteDecision(kind=PlanKind.AGENTIC, entities=entities, reasoning=intent.reasoning)

    if not tiers:
        # The classifier named only tiers this namespace cannot serve. If the
        # namespace has documents, let them try the question rather than refusing:
        # a documents-only namespace can answer a figure or list the classifier
        # wrongly tagged "structured" (a figure a document could state is knowledge,
        # LLD rev 16). NO_SOURCE is kept only when the namespace has no documents to
        # fall back on either, so it truly lacks a kind of source that could attempt
        # the question (for example a structured-only namespace asked for a table it
        # does not have, with no narrative to read instead).
        if not (has_documents and Tier.KNOWLEDGE in allowed_tiers):
            # ANSWER: nothing in this namespace can answer it.
            return RouteDecision(kind=PlanKind.NO_SOURCE, entities=entities, reasoning=intent.reasoning)
        tiers = (Tier.KNOWLEDGE,)
    if len(tiers) > 1:
        # THINK: related tiers go to deep reasoning, which composes one answer.
        return RouteDecision(kind=PlanKind.AGENTIC, tiers=tiers, entities=entities, reasoning=intent.reasoning)
    if flags.exhaustive and tiers[0] is Tier.KNOWLEDGE and not exhaustive_single_tier:
        # THINK: an enumeration over a document set ("for each X give its Y", "list
        # every Z") goes to deep reasoning when the single-tier breadth path is off
        # (``EXHAUSTIVE_SINGLE_TIER`` in config.py). When it is on, the single tier answers it with a
        # wider passage search and the per-document synthesis window, and a hedged
        # answer still escalates to deep reasoning.
        return RouteDecision(kind=PlanKind.AGENTIC, tiers=tiers, entities=entities, reasoning=intent.reasoning)
    if (
        escalate_on_documents
        and _document_relevant(documents, doc_standout_margin)
        and tiers[0] in _METRIC_OR_STRUCTURED
    ):
        # THINK: a figure question with a relevant document; deep reasoning adds the caveat.
        return RouteDecision(kind=PlanKind.AGENTIC, tiers=tiers, entities=entities, reasoning=intent.reasoning)
    # ANSWER: the one tier that fits.
    return RouteDecision(
        kind=PlanKind.SINGLE_TIER,
        tiers=tiers,
        entities=entities,
        predicates=flags.predicates,
        relation=relation,
        reasoning=intent.reasoning,
    )


def _is_hybrid(flags: RouterFlags, allowed_tiers: Collection[Tier], *, nested: bool) -> bool:
    """Whether the question is a structured filter plus a narrative condition (a HYBRID plan).

    True when the classifier named BOTH the structured and knowledge tiers — its
    rule for "the database could give these rows, but a condition narrows them that
    is stated only in report narrative" — the namespace can serve both, the
    question is answered as a whole (not a nested leg), and it is not causal. A
    causal question stays with deep reasoning, which composes the "why". Multi-step
    chains are handled before this is reached. The signal is the classifier's own
    both-tiers verdict, so the rule names no question text and no data value.

    Only a count or list (``aggregate`` or ``lookup``) can be one: the split always
    computes a count, a distinct list or a grouping, so a comparison or definition
    would get an answer nobody asked for. A question that also names a governed
    metric, or whose several parts the classifier says combine (a figure plus what a
    report says about it), stays with deep reasoning, which answers it as a whole. A
    single-part question keeps the hybrid plan whatever its relation: the classifier
    is told to pick ``combine`` when unsure, and the hybrid rule itself combines the
    rows with the report condition.
    """
    if nested or flags.operation not in (Operation.AGGREGATE, Operation.LOOKUP):
        return False
    if Tier.METRIC in flags.tiers:
        return False
    if flags.relation is Relation.COMBINE and len(flags.parts) > 1:
        return False
    if not ({Tier.STRUCTURED, Tier.KNOWLEDGE} <= set(flags.tiers)):
        return False
    return {Tier.STRUCTURED, Tier.KNOWLEDGE} <= set(allowed_tiers)


def _parts_on_tables(parts: tuple[QuestionPart, ...]) -> tuple[QuestionPart, ...]:
    """``parts`` with every documents-only part moved to the structured tier."""
    return tuple(
        replace(p, tiers=(Tier.STRUCTURED,)) if isinstance(p, QuestionPart) and p.tiers == (Tier.KNOWLEDGE,) else p
        for p in parts
    )


def _all_parts_single_tier(parts: Collection[object]) -> bool:
    """Whether every part names exactly one tier, so a task plan can route each on its own.

    A step with no tier says nothing about how it is answered, and one with
    several needs reasoning across them; either sends the question to deep
    reasoning instead.
    """
    return all(isinstance(p, QuestionPart) and len(p.tiers) == 1 for p in parts)


def _some_part_has_data(parts: Collection[object]) -> bool:
    """Whether at least one step reads a metric or a table, so its answer can feed the next step.

    A step answered from documents returns prose, not a value to bind, so a plan whose
    steps all read documents goes to deep reasoning, which reads the documents across
    steps itself instead of handing one step's prose to the next.
    """
    return any(isinstance(p, QuestionPart) and any(t in _METRIC_OR_STRUCTURED for t in p.tiers) for p in parts)


def reconcile(decision: RouteDecision, runnable_tiers: Collection[Tier]) -> ExecutionPlan:
    """PRUNE: drop tiers whose preflight returned ``SKIP`` and produce the execution plan.

    Args:
        decision: The plan ``decide()`` chose.
        runnable_tiers: The tiers whose per-tier preflight ``decide()`` did not
            return ``SKIP``. For Tier 3 that is ``Tier3Preflight.decide()``, which
            never skips the tier; its narrower ``vector_search()`` decision only
            switches off the vector-search sub-step inside Tier 3 and must not be
            used here, or a namespace with a graph but no documents source would
            lose Tier 3 entirely.
    """
    runnable = set(runnable_tiers)
    # Every plan keeps what the question said: its parts, entities and predicates.
    carried = {"parts": decision.parts, "entities": decision.entities, "predicates": decision.predicates}
    if decision.kind is PlanKind.CLARIFY or decision.kind is PlanKind.NO_SOURCE:
        return ExecutionPlan(kind=decision.kind, tiers=decision.tiers, clarification=decision.clarification, **carried)
    if decision.kind in (PlanKind.TASK, PlanKind.COMPOUND):
        # Each part or step is routed on its own; with no tier runnable at all, none can answer.
        kind = decision.kind if runnable else PlanKind.NO_SOURCE
        return ExecutionPlan(kind=kind, tiers=decision.tiers, **carried)

    if decision.kind is PlanKind.HYBRID:
        # The hybrid plan needs BOTH tiers: the structured tier to produce the
        # candidate record ids and answer columns, and the knowledge tier to read
        # each candidate's report. If either was skipped by preflight it cannot run,
        # so it falls back to deep reasoning (today's path) when any tier can run,
        # and to no source only when none can.
        needed = {Tier.STRUCTURED, Tier.KNOWLEDGE}
        dropped = tuple(t for t in decision.tiers if t not in runnable)
        if needed <= runnable:
            return ExecutionPlan(kind=PlanKind.HYBRID, tiers=decision.tiers, **carried)
        fallback = PlanKind.AGENTIC if runnable else PlanKind.NO_SOURCE
        survivors = tuple(t for t in decision.tiers if t in runnable)
        return ExecutionPlan(kind=fallback, tiers=survivors, dropped_tiers=dropped, **carried)

    survivors = tuple(t for t in decision.tiers if t in runnable)
    dropped = tuple(t for t in decision.tiers if t not in runnable)
    # Deep reasoning, or a single-tier plan whose tier was skipped, runs whenever any
    # tier can run; otherwise there is no source.
    fallback = PlanKind.AGENTIC if runnable else PlanKind.NO_SOURCE
    if decision.kind is PlanKind.AGENTIC:
        return ExecutionPlan(kind=fallback, tiers=survivors, dropped_tiers=dropped, **carried)
    if not survivors:
        # The one tier the question needed was skipped.
        return ExecutionPlan(kind=fallback, dropped_tiers=dropped, **carried)
    return ExecutionPlan(kind=PlanKind.SINGLE_TIER, tiers=survivors, dropped_tiers=dropped, **carried)
