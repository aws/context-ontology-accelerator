# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the routing pipeline (``router.route``) and the metric-matcher adapter.

The router's own components are real (the preflights, ``MetricResolver``, ``decide``,
``reconcile``, ``check_relation``); only the network edges are faked: the embedding
call, the intent classifier, the document retriever and the guardrail screener. The
metric matcher is faked where a test drives a specific plan, and the real
``MetricResolverMatcher`` is exercised directly for its own rules.
"""

from __future__ import annotations

import pytest
import structlog
from coa_common.guardrail_screener import ScreeningResult
from coa_serve.clients.sources_registry import SourceComposition
from coa_serve.preflight.checks import Tier1Preflight, Tier2Preflight, Tier3Preflight
from coa_serve.router import (
    Clarification,
    ClarificationOption,
    MetricMatchResult,
    MetricResolverMatcher,
    Operation,
    PlanKind,
    QueryIntent,
    QuestionPart,
    Relation,
    RelationRule,
    Router,
    RouterFlags,
    Tier,
)
from coa_serve.tier1.metric_resolver import MetricResolver
from coa_serve.tier2.skip.evaluator import Tier2SkipDecision
from coa_serve.tier3.vector_retriever import ChunkResult
from coa_serve.trace import TraceCollector

from .conftest import SEED_METRICS_FINANCE

pytestmark = pytest.mark.unit

_MIN_SCORE = 0.41


# ── Fakes at the network edges ───────────────────────────────────────────────────


async def _embed_ok(_text: str) -> list[float]:
    return [0.1, 0.2, 0.3]


async def _embed_fail(_text: str) -> list[float]:
    raise RuntimeError("embedding backend down")


class FakeClassifier:
    """Records each classify call and returns a fixed intent, or raises a fixed error."""

    def __init__(self, intent: QueryIntent | None = None, *, error: Exception | None = None) -> None:
        self._intent = intent or _intent(tiers=(Tier.STRUCTURED,), operation=Operation.LOOKUP)
        self._error = error
        self.calls: list[dict] = []

    async def classify(self, query, grounding, *, answering_clarification=False, reply_text=None) -> QueryIntent:
        self.calls.append(
            {
                "query": query,
                "grounding": grounding,
                "answering_clarification": answering_clarification,
                "reply_text": reply_text,
            }
        )
        if self._error is not None:
            raise self._error
        return self._intent


class FakeMatcher:
    """A controllable :class:`MetricMatcher` for driving a specific plan."""

    def __init__(
        self, result: MetricMatchResult | None = None, *, part_metrics: dict[str, tuple[str, ...]] | None = None
    ) -> None:
        self._result = result or MetricMatchResult()
        self._part_metrics = part_metrics or {}

    async def match(self, query, namespace, *, options, profile) -> MetricMatchResult:
        return self._result

    async def match_part(self, text, namespace, *, profile) -> tuple[str, ...]:
        return self._part_metrics.get(text, ())


class FakeRetriever:
    """A Tier 3 vector retriever that returns fixed chunks."""

    def __init__(self, chunks: list[ChunkResult]) -> None:
        self._chunks = chunks

    async def search(self, embedding, namespace, *, top_k=5) -> list[ChunkResult]:
        return list(self._chunks)


class AllowAllScreener:
    """A retrieval-guardrail screener that passes every text."""

    async def ascreen_texts(self, texts, *, source="INPUT") -> list[ScreeningResult]:
        return [ScreeningResult(text_index=i, passed=True, action="NONE") for i in range(len(texts))]


class SkipTier2Evaluator:
    """A Tier 2 skip evaluator that always proves Tier 2 cannot contribute."""

    async def should_skip_tier2(self, query, namespace, embedding, *, trace) -> Tier2SkipDecision:
        return Tier2SkipDecision.SKIP


# ── Builders ─────────────────────────────────────────────────────────────────────


def _intent(**flags) -> QueryIntent:
    entities = flags.pop("entities", ())
    clarification = flags.pop("clarification", None)
    resolved_query = flags.pop("resolved_query", "")
    return QueryIntent(
        flags=RouterFlags(**flags), entities=entities, clarification=clarification, resolved_query=resolved_query
    )


def _composition(*, structured: bool, documents: bool) -> SourceComposition:
    return SourceComposition(has_structured_source=structured, has_unstructured_source=documents)


def _chunk(score: float, *, doc: str = "s3://b/x.pdf", text: str = "chunk text") -> ChunkResult:
    return ChunkResult(chunk_id="c1", text=text, source_doc=doc, relevance_score=score)


def _finance_resolver() -> MetricResolver:
    return MetricResolver(seed=SEED_METRICS_FINANCE)


def _router(
    *,
    matcher=None,
    classifier=None,
    embed=_embed_ok,
    retriever=None,
    screener=None,
    metric_resolver=None,
    skip_evaluator=None,
) -> Router:
    resolver = metric_resolver if metric_resolver is not None else MetricResolver(seed=[])
    return Router(
        embed=embed,
        matcher=matcher or FakeMatcher(),
        classifier=classifier or FakeClassifier(),
        tier1_preflight=Tier1Preflight(resolver),
        tier2_preflight=Tier2Preflight(skip_evaluator),
        tier3_preflight=Tier3Preflight(),
        doc_min_score=_MIN_SCORE,
        document_retriever=retriever,
        screener=screener,
        embed_model="embed-model-x",
    )


async def _route(router: Router, query: str, namespace: str, composition: SourceComposition, **kw):
    return await router.route(query, namespace, composition=composition, trace=TraceCollector(), **kw)


_CONFIDENT = MetricMatchResult(confident=True, metrics=("net_revenue",), grounding=("net_revenue",))


# ── Fast path ────────────────────────────────────────────────────────────────────


async def test_fast_path_documents_free_namespace_fires_no_classifier():
    classifier = FakeClassifier()
    router = _router(matcher=FakeMatcher(_CONFIDENT), classifier=classifier, metric_resolver=_finance_resolver())
    outcome = await _route(router, "net revenue", "finance", _composition(structured=True, documents=False))
    assert outcome.fast_path is True
    assert classifier.calls == []
    assert outcome.intent is None
    assert outcome.plan is not None
    assert outcome.plan.kind is PlanKind.SINGLE_TIER
    assert outcome.plan.tiers == (Tier.METRIC,)
    assert outcome.log.fast_path is True
    assert outcome.query == "net revenue"


async def test_fast_path_mixed_namespace_with_no_relevant_document():
    classifier = FakeClassifier()
    router = _router(
        matcher=FakeMatcher(_CONFIDENT),
        classifier=classifier,
        retriever=FakeRetriever([_chunk(0.30)]),  # below the 0.41 threshold
        screener=AllowAllScreener(),
        metric_resolver=_finance_resolver(),
    )
    outcome = await _route(router, "net revenue", "finance", _composition(structured=True, documents=True))
    assert outcome.fast_path is True
    assert classifier.calls == []
    assert outcome.documents.relevant_docs is False
    # The screener was wired through: a title only grounds the classifier once screened.
    assert outcome.documents.screened is True
    assert outcome.documents.top_score == pytest.approx(0.30)


async def test_relevant_document_blocks_the_fast_path():
    classifier = FakeClassifier(_intent(tiers=(Tier.METRIC,), operation=Operation.LOOKUP))
    router = _router(
        matcher=FakeMatcher(_CONFIDENT),
        classifier=classifier,
        retriever=FakeRetriever([_chunk(0.55, text="Net revenue excludes returns.")]),
        screener=AllowAllScreener(),
        metric_resolver=_finance_resolver(),
    )
    outcome = await _route(router, "net revenue", "finance", _composition(structured=True, documents=True))
    assert outcome.fast_path is False
    assert len(classifier.calls) == 1
    assert outcome.documents.relevant_docs is True
    # A figure question with a relevant document is sent to deep reasoning (decide §2.2.2).
    assert outcome.plan.kind is PlanKind.AGENTIC


async def test_nested_leg_does_not_escalate_on_a_relevant_document():
    # A compound part (and a task step) runs beside its siblings in one request
    # budget, so a relevant document does not send it to deep reasoning; the whole
    # question still does. A standout document (0.58 leads 0.44) is used so the
    # escalation is driven by the nesting, not the margin.
    comp = _composition(structured=True, documents=True)

    def mk():
        return _router(
            classifier=FakeClassifier(_intent(tiers=(Tier.STRUCTURED,), operation=Operation.AGGREGATE)),
            retriever=FakeRetriever([_chunk(0.58), _chunk(0.44)]),
            screener=AllowAllScreener(),
        )

    whole = await _route(mk(), "how many accidents in Texas in 2005", "ntsb", comp)
    assert whole.documents.relevant_docs is True
    assert whole.plan.kind is PlanKind.AGENTIC

    for kw in ({"nested": True}, {"nested": True, "task_step": True}):
        leg = await _route(mk(), "how many accidents in Texas in 2005", "ntsb", comp, **kw)
        assert leg.plan.kind is PlanKind.SINGLE_TIER
        assert leg.plan.tiers == (Tier.STRUCTURED,)


async def test_an_embedding_failure_in_a_mixed_namespace_does_not_take_the_fast_path():
    classifier = FakeClassifier(_intent(tiers=(Tier.METRIC,), operation=Operation.LOOKUP))
    router = _router(
        matcher=FakeMatcher(_CONFIDENT),
        classifier=classifier,
        embed=_embed_fail,
        metric_resolver=_finance_resolver(),
    )
    outcome = await _route(router, "net revenue", "finance", _composition(structured=True, documents=True))
    # Document relevance could not be checked, so the classifier path runs instead.
    assert outcome.fast_path is False
    assert len(classifier.calls) == 1
    assert outcome.documents.degraded is True


# ── Every plan kind reachable ─────────────────────────────────────────────────────


async def test_single_tier_plan():
    classifier = FakeClassifier(_intent(tiers=(Tier.STRUCTURED,), operation=Operation.LOOKUP))
    router = _router(classifier=classifier, metric_resolver=_finance_resolver())
    outcome = await _route(router, "status of order 42", "finance", _composition(structured=True, documents=False))
    assert outcome.plan.kind is PlanKind.SINGLE_TIER
    assert outcome.plan.tiers == (Tier.STRUCTURED,)
    assert outcome.intent is not None


async def test_agentic_plan_from_a_causal_question():
    classifier = FakeClassifier(_intent(tiers=(Tier.METRIC,), operation=Operation.CAUSAL))
    router = _router(classifier=classifier, metric_resolver=_finance_resolver())
    outcome = await _route(router, "why did revenue drop", "finance", _composition(structured=True, documents=False))
    assert outcome.plan.kind is PlanKind.AGENTIC


async def test_compound_plan_from_unrelated_parts():
    parts = (QuestionPart("Q3 net revenue", (Tier.METRIC,)), QuestionPart("travel policy", (Tier.KNOWLEDGE,)))
    classifier = FakeClassifier(
        _intent(tiers=(Tier.METRIC, Tier.KNOWLEDGE), parts=parts, relation=Relation.INDEPENDENT)
    )
    router = _router(classifier=classifier, metric_resolver=_finance_resolver())
    outcome = await _route(
        router, "revenue and travel policy", "finance", _composition(structured=True, documents=True)
    )
    assert outcome.plan.kind is PlanKind.COMPOUND
    # No shared subject was found, so independent stands.
    assert outcome.log.relation_overturned is None
    assert len(outcome.log.parts) == 2


async def test_task_plan_from_dependent_single_tier_steps():
    parts = (
        QuestionPart("lowest-revenue region", (Tier.STRUCTURED,)),
        QuestionPart("who manages it", (Tier.STRUCTURED,)),
    )
    classifier = FakeClassifier(_intent(tiers=(Tier.STRUCTURED,), operation=Operation.MULTI_STEP, parts=parts))
    router = _router(classifier=classifier, metric_resolver=_finance_resolver())
    outcome = await _route(router, "region and manager", "finance", _composition(structured=True, documents=False))
    assert outcome.plan.kind is PlanKind.TASK


async def test_clarify_plan_for_an_ambiguous_question():
    clar = Clarification(
        question="Which revenue?",
        options=(ClarificationOption("1", "Gross", "gross revenue"), ClarificationOption("2", "Net", "net revenue")),
    )
    classifier = FakeClassifier(_intent(tiers=(Tier.METRIC,), ambiguous=True, clarification=clar))
    router = _router(classifier=classifier, metric_resolver=_finance_resolver())
    outcome = await _route(router, "revenue in Q3", "finance", _composition(structured=True, documents=False))
    assert outcome.plan.kind is PlanKind.CLARIFY
    assert outcome.plan.clarification is clar


async def test_documents_namespace_falls_back_to_knowledge_when_named_tier_is_unservable():
    # A figure/list question in a documents-only namespace whose classifier named
    # only a structured tier: the documents can try it, so it routes to knowledge
    # rather than "No source in this namespace". Fails before the fix (NO_SOURCE).
    classifier = FakeClassifier(_intent(tiers=(Tier.STRUCTURED,), operation=Operation.LOOKUP))
    router = _router(classifier=classifier)
    outcome = await _route(router, "how many orders", "docs", _composition(structured=False, documents=True))
    assert outcome.plan.kind is PlanKind.SINGLE_TIER
    assert outcome.plan.tiers == (Tier.KNOWLEDGE,)


async def test_no_source_plan_when_the_namespace_has_no_servable_source():
    # No database and no documents: the namespace truly lacks a source for the question.
    classifier = FakeClassifier(_intent(tiers=(Tier.STRUCTURED,), operation=Operation.LOOKUP))
    router = _router(classifier=classifier)
    outcome = await _route(router, "how many orders", "empty", _composition(structured=False, documents=False))
    assert outcome.plan.kind is PlanKind.NO_SOURCE


async def test_reconcile_drops_a_tier_whose_preflight_skips_it():
    classifier = FakeClassifier(_intent(tiers=(Tier.STRUCTURED,), operation=Operation.LOOKUP))
    router = _router(classifier=classifier, metric_resolver=_finance_resolver(), skip_evaluator=SkipTier2Evaluator())
    outcome = await _route(router, "status of order 42", "finance", _composition(structured=True, documents=False))
    # Tier 2 is skipped, so the single-tier structured plan loses its only tier; deep reasoning runs instead.
    assert outcome.plan.kind is PlanKind.AGENTIC
    assert outcome.log.reconcile_dropped == (Tier.STRUCTURED,)


# ── Router error paths ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("error", [TimeoutError("router timed out"), ValueError("unusable verdict")])
async def test_classifier_failure_sets_router_error(error):
    classifier = FakeClassifier(error=error)
    router = _router(classifier=classifier, metric_resolver=_finance_resolver())
    outcome = await _route(router, "something", "finance", _composition(structured=True, documents=False))
    assert outcome.router_error is True
    assert outcome.plan is None
    assert outcome.intent is None
    assert outcome.log.router_error is True
    # The original question is carried so the cascade reruns it unchanged.
    assert outcome.query == "something"


# ── Per-part relation ──────────────────────────────────────────────────────────────


async def test_per_part_shared_metric_overturns_independent_to_combine():
    parts = (QuestionPart("Q3 net revenue", (Tier.METRIC,)), QuestionPart("net revenue by region", (Tier.STRUCTURED,)))
    classifier = FakeClassifier(
        _intent(tiers=(Tier.METRIC, Tier.STRUCTURED), parts=parts, relation=Relation.INDEPENDENT)
    )
    matcher = FakeMatcher(part_metrics={"Q3 net revenue": ("net_revenue",), "net revenue by region": ("net_revenue",)})
    router = _router(matcher=matcher, classifier=classifier, metric_resolver=_finance_resolver())
    outcome = await _route(
        router, "revenue overall and by region", "finance", _composition(structured=True, documents=True)
    )
    # The shared metric combines the parts, so the question is not split; two tiers -> deep reasoning.
    assert outcome.plan.kind is PlanKind.AGENTIC
    assert outcome.log.relation_overturned is not None
    assert outcome.log.relation_overturned.rule is RelationRule.SHARED_METRIC
    assert outcome.log.parts[0].metrics == ("net_revenue",)


# ── Clarify policy ─────────────────────────────────────────────────────────────────


async def test_reply_tells_the_classifier_it_answers_a_follow_up_and_is_not_clarified():
    clar = Clarification(
        question="Which revenue?",
        options=(ClarificationOption("1", "Gross", "gross revenue"), ClarificationOption("2", "Net", "net revenue")),
    )
    classifier = FakeClassifier(_intent(tiers=(Tier.METRIC,), ambiguous=True, clarification=clar))
    router = _router(classifier=classifier, metric_resolver=_finance_resolver())
    options = {"answersClarification": {"id": "clr_abc"}}
    outcome = await _route(
        router, "net revenue", "finance", _composition(structured=True, documents=False), options=options
    )
    assert classifier.calls[0]["answering_clarification"] is True
    assert classifier.calls[0]["reply_text"] is None
    # A reply is never clarified again.
    assert outcome.plan.kind is not PlanKind.CLARIFY


async def test_opt_out_answers_the_most_likely_meaning_without_clarifying():
    clar = Clarification(
        question="Which revenue?",
        options=(ClarificationOption("1", "Gross", "gross revenue"), ClarificationOption("2", "Net", "net revenue")),
    )
    classifier = FakeClassifier(_intent(tiers=(Tier.METRIC,), ambiguous=True, clarification=clar))
    router = _router(classifier=classifier, metric_resolver=_finance_resolver())
    options = {"allowClarification": False}
    outcome = await _route(
        router, "revenue in Q3", "finance", _composition(structured=True, documents=False), options=options
    )
    # An opted-out first question is not a reply, so the classifier is not told it answers a follow-up.
    assert classifier.calls[0]["answering_clarification"] is False
    assert outcome.plan.kind is not PlanKind.CLARIFY
    # The first meaning is the one that runs, and the answer will say which was used.
    assert outcome.interpretation is not None
    assert outcome.query == "gross revenue"


async def test_typed_answer_rewrites_the_query_to_the_resolved_meaning():
    classifier = FakeClassifier(
        _intent(tiers=(Tier.METRIC,), operation=Operation.LOOKUP, resolved_query="net revenue in Q3")
    )
    router = _router(classifier=classifier, metric_resolver=_finance_resolver())
    options = {"answersClarification": {"id": "clr_abc", "text": "the net one"}}
    outcome = await _route(
        router, "revenue in Q3", "finance", _composition(structured=True, documents=False), options=options
    )
    assert classifier.calls[0]["reply_text"] == "the net one"
    assert outcome.query == "net revenue in Q3"
    assert outcome.interpretation is not None and outcome.interpretation.query == "net revenue in Q3"


async def test_a_dependent_multi_part_question_does_not_match_each_part():
    # The per-part matches only feed the independent-relation check, so a dependent
    # (task) question embeds once, for the whole question.
    embedded: list[str] = []

    async def embed(text: str) -> list[float]:
        embedded.append(text)
        return [0.1, 0.2]

    classifier = FakeClassifier(
        _intent(
            tiers=(Tier.STRUCTURED,),
            operation=Operation.MULTI_STEP,
            parts=(QuestionPart("lowest region", (Tier.STRUCTURED,)), QuestionPart("its manager", (Tier.STRUCTURED,))),
            relation=Relation.DEPENDENT,
        )
    )
    router = _router(classifier=classifier, metric_resolver=_finance_resolver(), embed=embed)
    await _route(router, "who manages the lowest region?", "finance", _composition(structured=True, documents=False))
    assert embedded == ["who manages the lowest region?"]


async def test_a_rewritten_question_is_embedded_as_rewritten():
    # The tiers answer the rewritten question, so the outcome's embedding is its own.
    embedded: list[str] = []

    async def embed(text: str) -> list[float]:
        embedded.append(text)
        return [float(len(text)), 0.0]

    classifier = FakeClassifier(
        _intent(tiers=(Tier.METRIC,), operation=Operation.LOOKUP, resolved_query="net revenue in Q3")
    )
    router = _router(classifier=classifier, metric_resolver=_finance_resolver(), embed=embed)
    options = {"answersClarification": {"id": "clr_abc", "text": "the net one"}}
    outcome = await _route(
        router, "revenue in Q3", "finance", _composition(structured=True, documents=False), options=options
    )
    assert embedded[-1] == "net revenue in Q3"
    assert outcome.embedding == [float(len("net revenue in Q3")), 0.0]


# ── Metric-matcher adapter (real MetricResolverMatcher) ────────────────────────────


async def test_matcher_confident_single_match():
    matcher = MetricResolverMatcher(_finance_resolver())
    result = await matcher.match("total_revenue", "finance", options={}, profile=None)
    assert result.confident is True
    assert result.metrics == ("total_revenue",)
    # The matched metric is listed first in the grounding.
    assert result.grounding[0] == "total_revenue"


async def test_matcher_residual_blocks_confidence_unless_dimensions_supplied():
    matcher = MetricResolverMatcher(_finance_resolver())
    without = await matcher.match("total_revenue for acme", "finance", options={}, profile=None)
    assert without.confident is False
    with_dims = await matcher.match(
        "total_revenue for acme", "finance", options={"dimensions": {"region": "west"}}, profile=None
    )
    assert with_dims.confident is True


async def test_matcher_grounding_is_filtered_by_allowed_metrics():
    matcher = MetricResolverMatcher(_finance_resolver())
    result = await matcher.match("anything", "finance", options={}, profile={"allowedMetrics": ["total_revenue"]})
    assert "total_revenue" in result.grounding
    assert "total_cost" not in result.grounding
    assert "Total Cost" not in result.grounding


async def test_matcher_empty_allowed_metrics_grounds_nothing():
    matcher = MetricResolverMatcher(_finance_resolver())
    result = await matcher.match("total_revenue", "finance", options={}, profile={"allowedMetrics": []})
    assert result.grounding == ()


async def test_matcher_no_profile_grounds_every_metric():
    matcher = MetricResolverMatcher(_finance_resolver())
    result = await matcher.match("anything", "finance", options={}, profile=None)
    assert "total_revenue" in result.grounding
    assert "total_cost" in result.grounding


async def test_matcher_part_metric_is_filtered_by_allowed_metrics():
    matcher = MetricResolverMatcher(_finance_resolver())
    allowed = await matcher.match_part("total_revenue", "finance", profile={"allowedMetrics": ["total_revenue"]})
    assert allowed == ("total_revenue",)
    denied = await matcher.match_part("total_revenue", "finance", profile={"allowedMetrics": ["total_cost"]})
    assert denied == ()


async def test_matcher_a_denied_metric_is_no_match_like_an_unknown_one():
    # A metric outside the grant answers as one that does not exist: no fast path for it, so the
    # caller cannot tell it from an unknown name by how (or how fast) the question is answered.
    matcher = MetricResolverMatcher(_finance_resolver())
    denied = await matcher.match("total_revenue", "finance", options={}, profile={"allowedMetrics": ["total_cost"]})
    unknown = await matcher.match(
        "gaphunt_zz_metric", "finance", options={}, profile={"allowedMetrics": ["total_cost"]}
    )
    assert denied.confident is False and denied.metrics == ()
    assert (denied.confident, denied.metrics, denied.grounding) == (
        unknown.confident,
        unknown.metrics,
        unknown.grounding,
    )


async def test_matcher_never_raises_when_the_resolver_fails():
    class _Boom:
        async def match(self, *_a, **_k):
            raise RuntimeError("neptune down")

        async def list_loaded(self, *_a, **_k):
            raise RuntimeError("neptune down")

    matcher = MetricResolverMatcher(_Boom())
    result = await matcher.match("x", "finance", options={}, profile=None)
    assert result.confident is False
    assert result.grounding == ()
    assert await matcher.match_part("x", "finance", profile=None) == ()


@pytest.mark.asyncio
async def test_matcher_logs_a_grant_denial_server_side_only():
    matcher = MetricResolverMatcher(_finance_resolver())
    with structlog.testing.capture_logs() as logs:
        denied = await matcher.match("total_revenue", "finance", options={}, profile={"allowedMetrics": ["total_cost"]})
        await matcher.match("gaphunt_zz_metric", "finance", options={}, profile={"allowedMetrics": ["total_cost"]})
    assert [e["namespace"] for e in logs if e["event"] == "metric_fast_path_denied_by_grant"] == ["finance"]
    assert "total_revenue" not in repr(denied)
