# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ``Orchestrator.resolve`` on the routed path (STEP-14 wiring).

These drive the real router pipeline (``Router.route`` -> ``decide`` ->
``reconcile``, the real preflights, the real clarify/interpretation helpers) with
fakes only at the network edges: the classifier's LLM, the embedding call, the
vector/retriever clients (left unconfigured so the searches fail open), the Tier-2
strategy and the Tier-1 executor, and the deep-reasoning retriever.
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from coa_common.constants import StructuredBackend
from coa_serve.clients.base import QueryResult
from coa_serve.clients.sources_registry import SourceComposition
from coa_serve.exceptions import (
    AccessDeniedError,
    NamespaceNotFoundError,
    QueryRejectedError,
    ValidationError,
)
from coa_serve.model_validation import ModelOverrideRefusedError
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import Orchestrator, _TierAttempts
from coa_serve.preflight import (
    RejectionCode,
    SystemPreflight,
    SystemVerdict,
    Tier1Preflight,
    Tier2Preflight,
    Tier3Preflight,
)
from coa_serve.router import (
    BedrockIntentClassifier,
    InvalidTaskPlanError,
    MetricMatchResult,
    Router,
    SubQuestion,
    TaskPlan,
)
from coa_serve.router.types import Tier
from coa_serve.step_ids import StepId
from coa_serve.tier1.graph.route import GraphOutcome
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier1.metric_types import GRAPH_MATCH_SOURCE
from coa_serve.tier2.strategy import StrategyOption, StrategyResult, StructuredQueryTier
from coa_serve.tier3.knowledge_retriever import Tier3Result
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit


# ── Edge fakes ────────────────────────────────────────────────────────────────


class _FakeLLM:
    """The classifier's LLM edge: returns a fixed verdict JSON and counts calls."""

    def __init__(self, verdict: str = "{}") -> None:
        self.verdict = verdict
        self.calls = 0
        self.model_id = "fake-router-model"

    async def converse(self, prompt: str, **_: object) -> SimpleNamespace:
        self.calls += 1
        return SimpleNamespace(text=self.verdict)


class _RoutingLLM:
    """A classifier edge that picks a verdict by the question in ``guard_content``.

    ``by_question`` maps a substring of the ``User question:`` guard block to the
    verdict JSON for that (sub-)question, so a compound or task plan can route each
    part to a different tier through one shared classifier.
    """

    def __init__(self, default: str = "{}", by_question: dict[str, str] | None = None) -> None:
        self.default = default
        self.by_question = by_question or {}
        self.calls = 0
        self.model_id = "fake-router-model"

    async def converse(self, prompt: str, *, guard_content: str | None = None, **_: object) -> SimpleNamespace:
        self.calls += 1
        # The first classify call is always the top question (routed before its
        # parts run); its parts share words with it, so match by needle only after.
        if self.calls == 1:
            return SimpleNamespace(text=self.default)
        question = guard_content or ""
        for needle, verdict in self.by_question.items():
            if needle in question:
                return SimpleNamespace(text=verdict)
        return SimpleNamespace(text=self.default)


class _FakePlanner:
    """A task planner edge: returns a prepared :class:`TaskPlan` without a model call."""

    def __init__(self, plan: TaskPlan) -> None:
        self._plan = plan

    async def decompose(self, question, grounding, parts=(), *, deadline) -> TaskPlan:  # noqa: ARG002
        return self._plan


class _FakeComposer:
    """A task composer edge: writes a fixed answer citing the first sub-answer."""

    async def compose(self, question, sub_answers, *, deadline, language=None) -> str:  # noqa: ARG002
        first = sub_answers[0].id[2:] if sub_answers else "1"
        return f"Composed answer. [^sub:{first}]"


class _RaisingPlanner:
    """A task planner edge whose decompose rejects the plan (→ deep reasoning)."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def decompose(self, question, grounding, parts=(), *, deadline):  # noqa: ARG002
        raise self._exc


class _BlockingScreener:
    """An output screener edge that blocks every text it is given."""

    def screen_texts(self, texts, *, source="INPUT"):  # noqa: ARG002
        return [SimpleNamespace(passed=False) for _ in texts]


class _GibberishPreflight:
    """A system preflight that rejects every request as GIBBERISH (no model call)."""

    async def check_request(self, query, namespace, options, *, known_terms=(), language=None):  # noqa: ARG002
        return SystemVerdict.reject(RejectionCode.GIBBERISH, "The question is not readable text.")


class _RaisingScreener:
    """An output screener edge whose screen_texts raises (a guardrail outage)."""

    def screen_texts(self, texts, *, source="INPUT"):  # noqa: ARG002
        raise RuntimeError("guardrail unavailable")


class _FakeBedrock:
    """The orchestrator's LLM client: supplies the embedding and a model id."""

    def __init__(self) -> None:
        self.model_id = "fake-model"
        self.embed_calls = 0

    async def embed(self, _text: str) -> list[float]:
        self.embed_calls += 1
        return [0.1, 0.2, 0.3]


class _FakeMatcher:
    """A controllable :class:`MetricMatcher` (the real one reads a network resolver)."""

    def __init__(self, *, confident: bool = False, metrics: tuple[str, ...] = ()) -> None:
        self._result = MetricMatchResult(confident=confident, metrics=metrics, grounding=metrics)

    async def match(self, _query, _namespace, *, options, profile) -> MetricMatchResult:  # noqa: ARG002
        return self._result

    async def match_part(self, _text, _namespace, *, profile) -> tuple[str, ...]:  # noqa: ARG002
        return ()


class _FakeMetricResolver:
    """The Tier-1 resolver edge, loaded=False so the Tier-1 preflight abstains (runnable)."""

    def __init__(self, *, match_result: MetricMatch | None = None) -> None:
        self.loaded = False
        self._match = match_result or MetricMatch(found=False)
        self.list_all_calls = 0
        self.match_queries: list[str] = []

    async def match(self, _query, _namespace, _permitted=None, *, compose_fragments=False) -> MetricMatch:  # noqa: ARG002
        # Ignores the grant filter, like a resolver returning a metric anyway: the
        # orchestrator's grant check after the match is the backstop under test.
        self.match_queries.append(_query)
        return self._match

    def list_all(self, _namespace) -> list[dict]:
        self.list_all_calls += 1
        return []

    async def list_loaded(self, _namespace) -> list[dict]:
        return []

    def is_stale(self, _namespace) -> bool:
        return False


class _FakeSources:
    """The sources registry edge: composition, existence and language lookups."""

    def __init__(self, composition: SourceComposition, *, exists: bool = True, language: str | None = None) -> None:
        self._composition = composition
        self._exists = exists
        self._language = language
        self.language_calls = 0

    async def get_source_composition(self, _namespace) -> SourceComposition:
        return self._composition

    async def namespace_exists(self, _namespace) -> bool:
        return self._exists

    async def namespace_language(self, _namespace) -> str | None:
        self.language_calls += 1
        return self._language


def _composition(*, structured: bool = True, unstructured: bool = False) -> SourceComposition:
    backends = frozenset({StructuredBackend.SQL}) if structured else frozenset()
    return SourceComposition(
        has_structured_source=structured, has_unstructured_source=unstructured, structured_backends=backends
    )


def _strategy_result(*, rows: list[dict], confidence: float) -> StrategyResult:
    columns = list(rows[0].keys()) if rows else ["id"]
    return StrategyResult(
        sql="SELECT 1",
        rows=rows,
        columns=columns,
        confidence=confidence,
        strategy_name=StrategyOption.ONTOP,
        trace_steps=[],
        ontop_assembly=True,
        sparql="SELECT ?x WHERE { ?x a :Thing }",
        row_count=len(rows),
        truncated=False,
        retrieved_tables=[],
        expanded_tables=[],
        ontology_version="",
    )


def _tier3_result(
    *,
    answer: str = "answer",
    passages: bool = True,
    could_not_answer: bool = False,
    insufficient_context: bool = False,
    confidence: float = 0.7,
) -> Tier3Result:
    return Tier3Result(
        synthesized_answer=answer,
        supporting_content=(({"chunkId": "c1", "text": "x"},) if passages else ()),
        graph_context=(),
        confidence=confidence,
        could_not_answer=could_not_answer,
        insufficient_context=insufficient_context,
    )


def _build(
    *,
    verdict: str = "{}",
    matcher: _FakeMatcher | None = None,
    metric_resolver: _FakeMetricResolver | None = None,
    composition: SourceComposition | None = None,
    strategy_result: StrategyResult | None = None,
    knowledge_result: Tier3Result | None = None,
    agentic: bool = True,
    executor_rows: list[dict] | None = None,
    executor_side_effect: Exception | None = None,
    exists: bool = True,
    language: str | None = None,
    classifier_llm: object | None = None,
    task_planner: object | None = None,
    task_composer: object | None = None,
    output_screener: object | None = None,
    system_preflight: object | None = None,
):
    """Build a routed orchestrator and return it with its edge fakes."""
    classifier_llm = classifier_llm or _FakeLLM(verdict)
    bedrock = _FakeBedrock()
    matcher = matcher or _FakeMatcher()
    metric_resolver = metric_resolver or _FakeMetricResolver()
    composition = composition or _composition()
    sources = _FakeSources(composition, exists=exists, language=language)

    strategy = MagicMock()
    strategy.name = StrategyOption.ONTOP
    strategy.supported_backends = frozenset({StructuredBackend.SQL})
    strategy.resolve = AsyncMock(return_value=strategy_result)
    # A routed structured single-tier plan now selects the deep-reasoning SQL agent
    # when unpinned, so the tier must carry a strategy named "deep-reasoning" for it
    # to resolve; it returns the same fake result. The ONTOP strategy above still
    # serves the default/fallback chains (nl_to_sql_first, pinned, metric-decline).
    deep_strategy = MagicMock()
    deep_strategy.name = StrategyOption.DEEP_REASONING
    deep_strategy.supported_backends = frozenset({StructuredBackend.SQL})
    deep_strategy.resolve = AsyncMock(return_value=strategy_result)
    structured_query_tier = StructuredQueryTier(strategies=[strategy, deep_strategy])

    knowledge = MagicMock()
    knowledge.lexical_enabled = False
    knowledge.resolve = AsyncMock(return_value=knowledge_result or _tier3_result())

    agentic_retriever = None
    if agentic:
        agentic_retriever = AsyncMock()
        agentic_retriever.resolve.return_value = _tier3_result(answer="deep answer")

    query_executor = None
    if executor_rows is not None or executor_side_effect is not None:
        query_executor = AsyncMock()
        result = (
            QueryResult(
                rows=executor_rows or [], columns=["total"], row_count=len(executor_rows or []), truncated=False
            )
            if executor_rows is not None
            else None
        )
        query_executor.execute = AsyncMock(return_value=result, side_effect=executor_side_effect)

    router = Router(
        embed=bedrock.embed,
        matcher=matcher,
        classifier=BedrockIntentClassifier(classifier_llm, guardrail_id=None),
        tier1_preflight=Tier1Preflight(metric_resolver),
        tier2_preflight=Tier2Preflight(None),
        tier3_preflight=Tier3Preflight(),
        doc_min_score=0.41,
    )
    orch = Orchestrator(
        metric_resolver=metric_resolver,
        knowledge_retriever=knowledge,
        structured_query_tier=structured_query_tier,
        query_executor=query_executor,
        bedrock_client=bedrock,
        sources_registry=sources,
        agentic_retriever=agentic_retriever,
        router=router,
        system_preflight=system_preflight if system_preflight is not None else SystemPreflight(sources),
        task_planner=task_planner,
        task_composer=task_composer,
        output_screener=output_screener,
    )
    return SimpleNamespace(
        orch=orch,
        classifier_llm=classifier_llm,
        bedrock=bedrock,
        agentic=agentic_retriever,
        knowledge=knowledge,
        strategy=strategy,
        deep_strategy=deep_strategy,
        sources=sources,
    )


def _request(query: str = "how many orders shipped?", options: dict | None = None) -> InvokeRequest:
    return InvokeRequest(query=query, namespace="ns1", options=options or {})


def _routing_step(trace: TraceCollector) -> dict:
    """The one ROUTING_SELECT trace step's detail, asserting there is exactly one routed record."""
    routed = [s for s in trace.steps if isinstance(s.detail, dict) and "planType" in s.detail]
    assert len(routed) == 1
    assert routed[0].step == StepId.ROUTING_SELECT.value
    return routed[0].detail


def _plan_types(trace: TraceCollector) -> list[str]:
    """Every routed ROUTING_SELECT record's plan type, top-level and nested, in order.

    A compound or task plan records its own ``ROUTING_SELECT`` and one per nested
    sub-question, so the top-level plan type is among (not the only) record.
    """
    return [s.detail["planType"] for s in trace.steps if isinstance(s.detail, dict) and "planType" in s.detail]


def _route_log(logs: list[dict]) -> dict:
    """The one top-level ``routing_select`` operator log record, asserting it is unique.

    A compound or task plan also emits a ``routing_select`` per nested sub-question;
    the top-level record is the one carrying the plan's own outcome (``compound`` /
    ``task`` / a single-tier label / a fallback), so callers pass the records they
    want and this just asserts a single match remains.
    """
    records = [r for r in logs if r.get("event") == "routing_select"]
    assert len(records) == 1, f"expected one routing_select record, got {len(records)}"
    return records[0]


def _route_logs(logs: list[dict]) -> list[dict]:
    """Every ``routing_select`` operator log record, in order (top-level and nested)."""
    return [r for r in logs if r.get("event") == "routing_select"]


# ── Plan kinds ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_single_tier_structured_returns_tier2_answer():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
    )
    resp = await env.orch.resolve(_request())
    assert resp.result.tier == 2
    assert resp.result.result_rows == [{"id": "1"}]
    assert resp.result.execution_mode == "standard"
    assert env.classifier_llm.calls == 1


def _spy_tier2_option(env, *, result: StrategyResult | None):
    """Replace the Tier-2 tier's ``resolve`` with a spy that records the ``option`` it was given."""
    captured: dict = {}

    async def fake_resolve(query, namespace, context, *, option, tier3_follows=True, structured_backends=None):  # noqa: ARG001
        captured["option"] = option
        return result

    env.orch._structured_query_tier.resolve = fake_resolve
    return captured


@pytest.mark.asyncio
async def test_routed_structured_plan_runs_the_writer_first_and_keeps_a_confident_answer():
    # A router-chosen structured plan with no strategy pin runs the single-shot
    # writer first; a confident answer with rows is kept, so the agent never runs.
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
    )
    resp = await env.orch.resolve(_request())
    assert resp.result.tier == 2
    assert env.strategy.resolve.await_count == 1
    env.deep_strategy.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unsure_writer_answer_gets_the_sql_agents_attempt():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.45),
    )
    await env.orch.resolve(_request())
    assert env.strategy.resolve.await_count == 1
    assert env.deep_strategy.resolve.await_count == 1


@pytest.mark.asyncio
async def test_a_zero_count_from_the_writer_gets_the_sql_agents_attempt():
    # A confident 0 is most often a guessed filter value, so the agent tries once.
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"c": "0"}], confidence=0.85),
    )
    await env.orch.resolve(_request())
    assert env.strategy.resolve.await_count == 1
    assert env.deep_strategy.resolve.await_count == 1


@pytest.mark.asyncio
async def test_a_writer_refusal_is_final_and_never_retried_by_the_agent():
    refusal = _strategy_result(rows=[{"answer": "NOT_ANSWERABLE_RANGE: the tables cover 2020-2023"}], confidence=0.9)
    refusal.sql = "SELECT 'NOT_ANSWERABLE_RANGE: the tables cover 2020-2023' AS answer"
    refusal.columns = ["answer"]
    env = _build(verdict='{"tiers": ["structured"], "operation": "lookup"}', strategy_result=refusal)
    env.deep_strategy.resolve = AsyncMock(return_value=_strategy_result(rows=[{"c": 7}], confidence=0.9))
    resp = await env.orch.resolve(_request("how many orders shipped in 2019?"))
    env.deep_strategy.resolve.assert_not_awaited()
    assert "2020-2023" in (resp.result.synthesized_answer or "")


@pytest.mark.asyncio
async def test_writer_rows_are_kept_when_the_agent_finds_none():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"c": 3}], confidence=0.4),
    )
    env.deep_strategy.resolve = AsyncMock(return_value=_strategy_result(rows=[], confidence=0.9))
    resp = await env.orch.resolve(_request())
    env.deep_strategy.resolve.assert_awaited_once()
    assert resp.result.result_rows == [{"c": 3}]


@pytest.mark.asyncio
async def test_an_agent_failure_keeps_the_writers_answer():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"c": 3}], confidence=0.4),
    )
    env.deep_strategy.resolve = AsyncMock(side_effect=RuntimeError("agent down"))
    resp = await env.orch.resolve(_request())
    assert resp.result.result_rows == [{"c": 3}]


@pytest.mark.asyncio
async def test_an_agent_access_denial_propagates():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"c": 3}], confidence=0.4),
    )
    env.deep_strategy.resolve = AsyncMock(side_effect=AccessDeniedError("denied"))
    with pytest.raises(AccessDeniedError):
        await env.orch.resolve(_request())


@pytest.mark.parametrize(
    ("row", "weak"),
    [
        ({"c": 0}, True),
        ({"c": "0"}, True),
        ({"p": "0.0%"}, True),
        ({"a": None, "b": 0}, True),
        ({"c": 3}, False),
        ({"name": "Italy"}, False),
        ({"c": 0, "name": "x"}, False),
        ({}, False),
    ],
)
def test_all_zero_or_null(row, weak):
    from coa_serve.orchestrator import _all_zero_or_null

    assert _all_zero_or_null(row) is weak


@pytest.mark.asyncio
async def test_agent_mode_runs_the_sql_agent_straight_away():
    env = _build(verdict='{"tiers": ["structured"], "operation": "lookup"}')
    env.orch._routed_sql_mode = "agent"
    captured = _spy_tier2_option(env, result=_strategy_result(rows=[{"id": "1"}], confidence=0.85))
    resp = await env.orch.resolve(_request())
    assert resp.result.tier == 2
    assert captured["option"] == StrategyOption.DEEP_REASONING


@pytest.mark.asyncio
async def test_task_steps_keep_the_single_shot_sql_writer():
    # Task steps run one after another inside the task budget, so a step never runs
    # the deep-reasoning SQL agent (one agent run would leave the next step no time).
    top = (
        '{"operation": "multi_step", "relation": "dependent", '
        '"parts": [{"text": "lowest region", "tiers": ["structured"]}, '
        '{"text": "its manager", "tiers": ["structured"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "region": '{"tiers": ["structured"], "operation": "lookup"}',
            "manages": '{"tiers": ["structured"], "operation": "lookup"}',
        },
    )
    plan = TaskPlan(
        "task_fixed",
        (
            SubQuestion("sq1", "Which region had the lowest Q3 net revenue?"),
            SubQuestion("sq2", "Who manages {sq1}?", depends_on=("sq1",)),
        ),
    )
    env = _build(
        classifier_llm=classifier,
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        task_planner=_FakePlanner(plan),
        task_composer=_FakeComposer(),
    )
    resp = await env.orch.resolve(_request("which region is lowest and who manages it?"))
    assert len(resp.result.sub_answers) == 2
    assert env.strategy.resolve.await_count == 2
    env.deep_strategy.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_routed_structured_plan_with_a_graph_source_keeps_default_chain():
    # The deep-reasoning agent writes SQL only, so a namespace with a graph source keeps
    # the default chain, which can also try NL-to-SPARQL.
    composition = SourceComposition(
        has_structured_source=True,
        has_unstructured_source=False,
        structured_backends=frozenset({StructuredBackend.SQL, StructuredBackend.RDF_SPARQL}),
    )
    env = _build(verdict='{"tiers": ["structured"], "operation": "lookup"}', composition=composition)
    captured = _spy_tier2_option(env, result=_strategy_result(rows=[{"id": "1"}], confidence=0.85))
    resp = await env.orch.resolve(_request())
    assert resp.result.tier == 2
    assert captured["option"] != StrategyOption.DEEP_REASONING


@pytest.mark.asyncio
async def test_routed_structured_plan_honours_caller_strategy_pin():
    # A caller-supplied options.strategy is never overridden by the deep-reasoning
    # default: the pin wins.
    env = _build(verdict='{"tiers": ["structured"], "operation": "lookup"}')
    captured = _spy_tier2_option(env, result=_strategy_result(rows=[{"id": "1"}], confidence=0.85))
    resp = await env.orch.resolve(_request(options={"strategy": "nl_to_sql"}))
    assert resp.result.tier == 2
    assert captured["option"] == StrategyOption.NL_TO_SQL


@pytest.mark.asyncio
async def test_metric_decline_fallthrough_keeps_default_strategy():
    # Tier 1 matched a governed metric but declined it (a residual qualifier it
    # cannot express), so Tier 2 extends the authored formula. That fall-through is
    # NOT a router-chosen structured plan, so it keeps the default chain rather than
    # the deep-reasoning agent, which does not forward the governed definition.
    declined = MetricMatch(
        found=True,
        match_count=1,
        metric_id="m1",
        metric_name="revenue",
        match_source="name",
        matched_text="revenue",
        residual="by region",
    )
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "lookup"}',
        metric_resolver=_FakeMetricResolver(match_result=declined),
    )
    captured = _spy_tier2_option(env, result=_strategy_result(rows=[{"id": "1"}], confidence=0.85))
    resp = await env.orch.resolve(_request())
    assert resp.result.tier == 2
    assert captured["option"] != StrategyOption.DEEP_REASONING
    from coa_serve.tier2.strategy import DEFAULT_STRATEGY

    assert captured["option"] == DEFAULT_STRATEGY


@pytest.mark.asyncio
async def test_single_tier_knowledge_returns_tier3_answer():
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        knowledge_result=_tier3_result(answer="a document answer", passages=True),
    )
    resp = await env.orch.resolve(_request("what is the travel policy?"))
    assert resp.result.tier == 3
    assert resp.result.synthesized_answer == "a document answer"
    assert resp.result.execution_mode == "standard"
    env.knowledge.resolve.assert_awaited_once()
    env.agentic.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_knowledge_could_not_answer_escalates_to_deep_reasoning():
    # Out-of-domain question: standard Tier 3 retrieved passages but answered nothing
    # (the synthesizer's refusal marker set could_not_answer). §2.2.1 gives it exactly
    # one deep-reasoning attempt, which answers.
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        knowledge_result=_tier3_result(
            answer="I cannot answer this question from the provided documents.",
            passages=True,
            could_not_answer=True,
            confidence=0.2,
        ),
    )
    resp = await env.orch.resolve(_request("who won the 2022 world cup?"))
    env.knowledge.resolve.assert_awaited_once()
    env.agentic.resolve.assert_awaited_once()
    assert resp.result.synthesized_answer == "deep answer"
    assert resp.result.execution_mode == "deep-reasoning"


@pytest.mark.asyncio
async def test_a_replaced_standard_answer_is_never_streamed():
    # The standard attempt streams a refusal, then deep reasoning answers: the client
    # must receive exactly the deep-reasoning answer's tokens, not both.
    refusal = _tier3_result(
        answer="I cannot answer this question from the provided documents.",
        passages=True,
        could_not_answer=True,
        confidence=0.2,
    )
    env = _build(verdict='{"tiers": ["knowledge"], "operation": "lookup"}', knowledge_result=refusal)

    async def standard(*_a, on_token=None, **_k):
        if on_token is not None:
            await on_token("I cannot answer")
        return refusal

    async def deep(*_a, on_token=None, **_k):
        if on_token is not None:
            await on_token("deep answer")
        return _tier3_result(answer="deep answer")

    env.knowledge.resolve.side_effect = standard
    env.agentic.resolve.side_effect = deep
    streamed: list[str] = []

    async def on_token(token: str) -> None:
        streamed.append(token)

    await env.orch.resolve(_request("who won the 2022 world cup?"), on_token=on_token)
    assert streamed == ["deep answer"]


@pytest.mark.asyncio
async def test_a_kept_standard_answer_is_streamed():
    answer = _tier3_result(answer="The policy allows 10 days.", passages=True)
    env = _build(verdict='{"tiers": ["knowledge"], "operation": "lookup"}', knowledge_result=answer)

    async def standard(*_a, on_token=None, **_k):
        if on_token is not None:
            await on_token("The policy ")
            await on_token("allows 10 days.")
        return answer

    env.knowledge.resolve.side_effect = standard
    streamed: list[str] = []

    async def on_token(token: str) -> None:
        streamed.append(token)

    await env.orch.resolve(_request("how many leave days?"), on_token=on_token)
    assert "".join(streamed) == "The policy allows 10 days."


@pytest.mark.asyncio
async def test_without_deep_reasoning_the_standard_answer_streams_as_it_is_written():
    # Nothing can replace the answer, so its tokens are not held back: each one
    # reaches the client before the synthesis returns.
    answer = _tier3_result(answer="The policy allows 10 days.", passages=True)
    env = _build(verdict='{"tiers": ["knowledge"], "operation": "lookup"}', knowledge_result=answer, agentic=False)
    streamed: list[str] = []
    seen_before_return: list[list[str]] = []

    async def standard(*_a, on_token=None, **_k):
        if on_token is not None:
            await on_token("The policy ")
            await on_token("allows 10 days.")
        seen_before_return.append(list(streamed))
        return answer

    env.knowledge.resolve.side_effect = standard

    async def on_token(token: str) -> None:
        streamed.append(token)

    await env.orch.resolve(_request("how many leave days?"), on_token=on_token)
    assert seen_before_return == [["The policy ", "allows 10 days."]]
    assert "".join(streamed) == "The policy allows 10 days."


@pytest.mark.asyncio
async def test_with_deep_reasoning_the_standard_tokens_wait_until_the_answer_is_kept():
    answer = _tier3_result(answer="The policy allows 10 days.", passages=True)
    env = _build(verdict='{"tiers": ["knowledge"], "operation": "lookup"}', knowledge_result=answer)
    streamed: list[str] = []
    seen_before_return: list[list[str]] = []

    async def standard(*_a, on_token=None, **_k):
        if on_token is not None:
            await on_token("The policy ")
        seen_before_return.append(list(streamed))
        return answer

    env.knowledge.resolve.side_effect = standard

    async def on_token(token: str) -> None:
        streamed.append(token)

    await env.orch.resolve(_request("how many leave days?"), on_token=on_token)
    assert seen_before_return == [[]]
    assert streamed == ["The policy "]


@pytest.mark.asyncio
async def test_knowledge_partial_answer_does_not_escalate():
    # A partial answer is an answer, not a refusal: could_not_answer stays False, so no
    # deep-reasoning attempt fires and the standard answer is returned as-is.
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        knowledge_result=_tier3_result(
            answer="The filings give only the nine-month figure.",
            passages=True,
            could_not_answer=False,
        ),
    )
    resp = await env.orch.resolve(_request("what is the full-year and nine-month figure?"))
    assert resp.result.tier == 3
    assert resp.result.synthesized_answer == "The filings give only the nine-month figure."
    env.agentic.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_knowledge_insufficient_context_escalates_to_deep_reasoning():
    # Standard Tier 3 retrieved relevant passages but they lacked the fact asked for, so
    # it hedged and set insufficient_context (the synthesizer's [INSUFFICIENT_CONTEXT]
    # marker). §2.2.1 gives it exactly one deep-reasoning attempt, which answers.
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        knowledge_result=_tier3_result(
            answer="The latest figure is not in the provided excerpts; the most recent shown is Q2.",
            passages=True,
            insufficient_context=True,
            confidence=0.2,
        ),
    )
    resp = await env.orch.resolve(_request("what was the gross margin in the latest 10-Q?"))
    env.knowledge.resolve.assert_awaited_once()
    env.agentic.resolve.assert_awaited_once()
    assert resp.result.synthesized_answer == "deep answer"
    assert resp.result.execution_mode == "deep-reasoning"


@pytest.mark.asyncio
async def test_knowledge_correct_bounded_answer_does_not_escalate():
    # A correct bounded answer carries NEITHER marker: it states the fact the documents
    # support, so no deep-reasoning attempt fires and it is returned as-is. This is the
    # regression guard — escalating such an answer could replace it with a worse one.
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        knowledge_result=_tier3_result(
            answer="The nine-month figure is $5M; the full-year figure is not in the filings.",
            passages=True,
            could_not_answer=False,
            insufficient_context=False,
        ),
    )
    resp = await env.orch.resolve(_request("full-year and nine-month figures?"))
    assert resp.result.tier == 3
    assert resp.result.synthesized_answer == "The nine-month figure is $5M; the full-year figure is not in the filings."
    env.agentic.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_knowledge_insufficient_context_and_deep_reasoning_also_hedges_returns_it():
    # Standard Tier 3 hedges (insufficient_context); the deep-reasoning attempt also
    # hedges. Deep reasoning's own result is returned as is — never re-escalated.
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        knowledge_result=_tier3_result(answer="cannot confirm", insufficient_context=True, confidence=0.2),
    )
    env.agentic.resolve.return_value = _tier3_result(
        answer="Still cannot confirm from these documents.",
        passages=True,
        insufficient_context=True,
        confidence=0.2,
    )
    resp = await env.orch.resolve(_request("what was the latest figure?"))
    env.agentic.resolve.assert_awaited_once()
    assert resp.result.synthesized_answer == "Still cannot confirm from these documents."
    assert resp.result.insufficient_context is True


@pytest.mark.asyncio
async def test_knowledge_could_not_answer_and_deep_reasoning_also_refuses_returns_low_confidence_refusal():
    # Both standard Tier 3 and the deep-reasoning attempt refuse: the result returned is
    # a plain refusal whose confidence is honestly low (not High), never the model's
    # self-rated confidence for a refusal.
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        knowledge_result=_tier3_result(answer="cannot answer", could_not_answer=True, confidence=0.2),
    )
    env.agentic.resolve.return_value = _tier3_result(
        answer="I cannot answer this question from the provided documents.",
        passages=True,
        could_not_answer=True,
        confidence=0.15,
    )
    resp = await env.orch.resolve(_request("what is the weather in seattle today?"))
    env.agentic.resolve.assert_awaited_once()
    assert resp.result.could_not_answer is True
    assert resp.result.confidence.score <= 0.2
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "lookup"}',
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_rows=[{"total": 42000}],
    )
    resp = await env.orch.resolve(_request("what was revenue?"))
    assert resp.result.tier == 1
    assert resp.result.result_rows == [{"total": 42000}]
    assert resp.result.execution_mode == "standard"


@pytest.mark.asyncio
async def test_metric_plan_with_no_matching_metric_is_answered_by_tier2():
    # The classifier said "metric" but no governed metric matches the question:
    # the route was wrong, not the answer empty, so Tier 2 answers it.
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "aggregate"}',
        metric_resolver=_FakeMetricResolver(),  # matches nothing
        strategy_result=_strategy_result(rows=[{"n": 761}], confidence=0.9),
    )
    resp = await env.orch.resolve(_request("how many schools are in alameda county?"))
    assert resp.result.tier == 2
    assert resp.result.result_rows == [{"n": 761}]


@pytest.mark.asyncio
async def test_metric_plan_with_no_matching_metric_and_no_database_stays_empty():
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "aggregate"}',
        metric_resolver=_FakeMetricResolver(),
        composition=_composition(structured=False, unstructured=False),
    )
    resp = await env.orch.resolve(_request("how many schools?"))
    assert resp.result.tier in (0, 1)
    assert not resp.result.result_rows


@pytest.mark.asyncio
async def test_agentic_plan_runs_deep_reasoning():
    env = _build(verdict='{"tiers": ["knowledge"], "operation": "causal"}')
    resp = await env.orch.resolve(_request("why did revenue drop?"))
    env.agentic.resolve.assert_awaited_once()
    assert resp.result.execution_mode == "deep-reasoning"
    assert resp.result.synthesized_answer == "deep answer"


@pytest.mark.asyncio
async def test_clarify_plan_returns_clarification():
    verdict = (
        '{"ambiguous": true, "tiers": ["metric"], '
        '"clarification": {"question": "which revenue?", '
        '"options": [{"label": "gross", "query": "gross revenue"}, {"label": "net", "query": "net revenue"}]}}'
    )
    env = _build(verdict=verdict)
    resp = await env.orch.resolve(_request("what was revenue?"))
    assert resp.result.clarification is not None
    assert resp.result.clarification.question == "which revenue?"
    assert len(resp.result.clarification.options) == 2
    assert resp.result.tier == 0
    env.agentic.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_source_plan_returns_outcome_code_and_no_llm():
    # A namespace with no database and no documents: no source can answer the question.
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        composition=_composition(structured=False, unstructured=False),
    )
    resp = await env.orch.resolve(_request("how many orders shipped?"))
    assert resp.result.outcome_code == "NO_ANSWERING_SOURCE"
    assert resp.result.synthesized_answer  # a one-line answer
    env.agentic.resolve.assert_not_awaited()
    env.knowledge.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_compound_plan_runs_parts_in_parallel_and_joins_them():
    # Two unrelated parts: a structured figure and a document question. Each is
    # routed on its own (nested) path and the answers are joined with no LLM call.
    top = (
        '{"tiers": ["structured", "knowledge"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "q3 net revenue", "tiers": ["structured"]}, '
        '{"text": "travel policy", "tiers": ["knowledge"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        knowledge_result=_tier3_result(answer="The travel policy allows economy fares.", passages=True),
    )
    trace = TraceCollector()
    resp = await env.orch.resolve(_request("net revenue and travel policy?"), trace=trace)
    assert "compound" in _plan_types(trace)
    assert resp.result.execution_mode == "standard"  # the join itself ran no loop
    assert resp.result.sub_answers is not None
    assert len(resp.result.sub_answers) == 2
    # The structured part's rows reach structured_rows; the document part's prose is in the answer.
    assert resp.result.structured_rows is not None
    assert resp.result.structured_rows[0].values == {"region": "West"}
    assert "travel policy" in resp.result.synthesized_answer
    env.agentic.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_task_plan_decomposes_runs_layers_and_composes():
    top = (
        '{"operation": "multi_step", "relation": "dependent", '
        '"parts": [{"text": "lowest region", "tiers": ["structured"]}, '
        '{"text": "its manager", "tiers": ["structured"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "region": '{"tiers": ["structured"], "operation": "lookup"}',
            "manages": '{"tiers": ["structured"], "operation": "lookup"}',
        },
    )
    plan = TaskPlan(
        "task_fixed",
        (
            SubQuestion("sq1", "Which region had the lowest Q3 net revenue?"),
            SubQuestion("sq2", "Who manages {sq1}?", depends_on=("sq1",)),
        ),
    )
    env = _build(
        classifier_llm=classifier,
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        task_planner=_FakePlanner(plan),
        task_composer=_FakeComposer(),
    )
    trace = TraceCollector()
    resp = await env.orch.resolve(_request("which region is lowest and who manages it?"), trace=trace)
    assert "task" in _plan_types(trace)
    assert resp.result.task_plan is not None
    assert resp.result.task_plan.task_id == "task_fixed"
    assert len(resp.result.task_plan.sub_questions) == 2
    assert len(resp.result.sub_answers) == 2
    assert resp.result.synthesized_answer.startswith("Composed answer.")
    assert ("sub", "sq1") in [(c.source_type, c.source_id) for c in resp.result.citations]


@pytest.mark.asyncio
async def test_task_steps_are_routed_as_task_steps_and_compound_parts_are_not():
    # Task legs reach the router with task_step=True and compound parts with
    # nested=True (task_step=False). Both are nested, so neither escalates on a
    # relevant document (route() uses ``not (nested or task_step)``); this test
    # pins the flags each path passes.
    top = (
        '{"operation": "multi_step", "relation": "dependent", '
        '"parts": [{"text": "lowest region", "tiers": ["structured"]}, '
        '{"text": "its manager", "tiers": ["structured"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "region": '{"tiers": ["structured"], "operation": "lookup"}',
            "manages": '{"tiers": ["structured"], "operation": "lookup"}',
        },
    )
    plan = TaskPlan(
        "task_steps",
        (
            SubQuestion("sq1", "Which region had the lowest Q3 net revenue?"),
            SubQuestion("sq2", "Who manages {sq1}?", depends_on=("sq1",)),
        ),
    )
    env = _build(
        classifier_llm=classifier,
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        task_planner=_FakePlanner(plan),
        task_composer=_FakeComposer(),
    )
    seen: list[tuple[bool, bool]] = []
    original = env.orch._router.route

    async def spy(*args, **kwargs):
        seen.append((kwargs.get("nested", False), kwargs.get("task_step", False)))
        return await original(*args, **kwargs)

    env.orch._router.route = spy
    await env.orch.resolve(_request("which region is lowest and who manages it?"))
    assert seen[0] == (False, False)  # the question itself
    assert seen[1:] and all(step == (True, True) for step in seen[1:])

    seen.clear()
    env = _build(
        classifier_llm=_RoutingLLM(
            default=_COMPOUND_STRUCTURED_KNOWLEDGE,
            by_question={
                "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
                "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
            },
        ),
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        knowledge_result=_tier3_result(answer="Economy fares are allowed."),
    )
    original = env.orch._router.route
    env.orch._router.route = spy
    await env.orch.resolve(_request("net revenue and travel policy?"))
    assert seen[1:] and all(part == (True, False) for part in seen[1:])


@pytest.mark.asyncio
async def test_task_plan_without_a_planner_runs_deep_reasoning():
    # No task planner wired: a TASK verdict falls back to deep reasoning (§3.2.5).
    verdict = (
        '{"operation": "multi_step", "relation": "dependent", '
        '"parts": [{"text": "lowest region", "tiers": ["structured"]}, '
        '{"text": "its manager", "tiers": ["structured"]}]}'
    )
    env = _build(verdict=verdict)
    resp = await env.orch.resolve(_request("which region is lowest and who manages it?"))
    env.agentic.resolve.assert_awaited_once()
    assert resp.result.execution_mode == "deep-reasoning"


@pytest.mark.asyncio
async def test_task_plan_invalid_plan_falls_back_to_deep_reasoning():
    # A planner that rejects the plan (InvalidTaskPlanError) sends the whole
    # question to deep reasoning (§3.2.5).
    verdict = (
        '{"operation": "multi_step", "relation": "dependent", '
        '"parts": [{"text": "lowest region", "tiers": ["structured"]}, '
        '{"text": "its manager", "tiers": ["structured"]}]}'
    )
    env = _build(verdict=verdict, task_planner=_RaisingPlanner(InvalidTaskPlanError("too many steps")))
    resp = await env.orch.resolve(_request("which region is lowest and who manages it?"))
    env.agentic.resolve.assert_awaited_once()
    assert resp.result.execution_mode == "deep-reasoning"
    assert resp.result.task_plan is None  # no plan ran


@pytest.mark.asyncio
async def test_compound_answer_blocked_by_output_guardrail_is_withheld():
    verdict = (
        '{"tiers": ["structured", "knowledge"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "q3 net revenue", "tiers": ["structured"]}, '
        '{"text": "travel policy", "tiers": ["knowledge"]}]}'
    )
    classifier = _RoutingLLM(
        default=verdict,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        output_screener=_BlockingScreener(),
    )
    resp = await env.orch.resolve(_request("net revenue and travel policy?"))
    assert resp.result.guardrail_blocked is True
    assert resp.result.confidence.score == 0.0
    # None of the blocked content's sources are returned.
    assert resp.result.structured_rows is None
    assert resp.result.sub_answers is None


@pytest.mark.asyncio
async def test_compound_answer_withheld_when_output_screener_errors():
    # Fail CLOSED: this is the only screening a no-synthesis join gets, so a screener
    # error withholds the answer exactly as a block does (4e8aabe2).
    verdict = (
        '{"tiers": ["structured", "knowledge"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "q3 net revenue", "tiers": ["structured"]}, '
        '{"text": "travel policy", "tiers": ["knowledge"]}]}'
    )
    classifier = _RoutingLLM(
        default=verdict,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        output_screener=_RaisingScreener(),
    )
    resp = await env.orch.resolve(_request("net revenue and travel policy?"))
    assert resp.result.guardrail_blocked is True
    assert resp.result.structured_rows is None
    assert resp.result.sub_answers is None


class _NoGuardrailScreener(_RaisingScreener):
    """An output screener with no guardrail configured right now: screening it would fail."""

    def has_guardrail(self) -> bool:
        return False


@pytest.mark.asyncio
async def test_compound_answer_returned_unscreened_when_no_guardrail_is_configured():
    # The screener is always built, so a guardrail enabled later in SSM screens the
    # answer without a redeploy; with none configured yet there is nothing to call.
    verdict = (
        '{"tiers": ["structured", "knowledge"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "q3 net revenue", "tiers": ["structured"]}, '
        '{"text": "travel policy", "tiers": ["knowledge"]}]}'
    )
    classifier = _RoutingLLM(
        default=verdict,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        output_screener=_NoGuardrailScreener(),
    )
    resp = await env.orch.resolve(_request("net revenue and travel policy?"))
    assert resp.result.guardrail_blocked is not True


@pytest.mark.asyncio
async def test_compound_schema_blind_scrubs_leg_identifiers():
    # A schema-blind caller's compound answer carries no schema identifiers: each
    # leg is scrubbed with the request's rights before the join, so the joined
    # answer and its sub-answers lose the ontology IRI a leg's prose echoed, while
    # the data rows survive (a0710335).
    from coa_serve.schema_visibility import SchemaVisibility, schema_visibility_scope

    top = (
        '{"tiers": ["structured", "knowledge"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "q3 net revenue", "tiers": ["structured"]}, '
        '{"text": "travel policy", "tiers": ["knowledge"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        knowledge_result=_tier3_result(
            answer="The policy is defined at http://ex.example/ontology#TravelExpense.", passages=True
        ),
    )
    blind = SchemaVisibility(source=False, ontology=False)
    with schema_visibility_scope("ns1", blind):
        resp = await env.orch.resolve(_request("net revenue and travel policy?"))
    # The ontology IRI from the knowledge leg is gone from the joined answer and the sub-answer.
    assert "#TravelExpense" not in resp.result.synthesized_answer
    assert all("#TravelExpense" not in (s.answer or "") for s in resp.result.sub_answers)
    # Data rows are kept — only identifiers are withheld, not the answer.
    assert resp.result.structured_rows[0].values == {"region": "West"}


# ── Fast path ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fast_path_fires_no_router_llm_call():
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        matcher=_FakeMatcher(confident=True, metrics=("revenue",)),
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_rows=[{"total": 42000}],
        composition=_composition(structured=True, unstructured=False),
    )
    resp = await env.orch.resolve(_request("what was revenue?"))
    assert env.classifier_llm.calls == 0  # the fast path fires no router LLM call
    assert resp.result.tier == 1
    assert resp.result.result_rows == [{"total": 42000}]


# ── Sliced metric -> Tier 2 with DeclinedMetricContext ─────────────────────────


@pytest.mark.asyncio
async def test_sliced_metric_routes_to_tier2_with_declined_context():
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        residual="by region",
        matched_text="revenue",
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "aggregate"}',
        metric_resolver=_FakeMetricResolver(match_result=match),
        strategy_result=_strategy_result(rows=[{"id": "east"}], confidence=0.85),
    )
    resp = await env.orch.resolve(_request("net revenue by region"))
    assert resp.result.tier == 2
    env.strategy.resolve.assert_awaited_once()
    context = env.strategy.resolve.await_args.args[2]
    assert context.declined_metric is not None  # the governed definition was forwarded


@pytest.mark.asyncio
async def test_routed_metric_decline_records_the_bypass_in_the_trace():
    # The routed twin of the cascade bypass tests in test_orchestrator.py: when the
    # router runs a metric plan and Tier 1 declines a residual qualifier its fixed SQL
    # cannot express, the t1.metric_match trace step must name the dropped span and
    # report that the governed definition was forwarded to Tier 2. This pins the
    # end-to-end-through-router observability that the integ gate tests can only
    # observe opportunistically (the deployed router does not always reach Tier 1 for
    # a qualified question, and no request option forces it there with the gate live).
    declined = MetricMatch(
        found=True,
        match_count=1,
        metric_id="m1",
        metric_name="revenue",
        match_source="name",
        matched_text="revenue",
        residual="by region",
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "lookup"}',
        metric_resolver=_FakeMetricResolver(match_result=declined),
        strategy_result=_strategy_result(rows=[{"id": "east"}], confidence=0.85),
    )
    resp = await env.orch.resolve(_request("net revenue by region"))
    assert resp.result.tier == 2  # declined, not answered by Tier 1's unfiltered aggregate
    step = next((s for s in resp.result.trace if s.step == "t1.metric_match"), None)
    assert step is not None
    assert step.status == "residual_qualifier_bypass"
    assert step.detail["unhandledQualifier"] == "by region"
    assert step.detail["governedDefinitionForwarded"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tier", "residual", "match_source", "withheld"),
    [
        ("metric", "last quarter", "name", frozenset({"m1"})),
        ("structured", "", "name", frozenset()),
        # Fragment and graph declines carry joined ids or segments, not one metric.
        ("metric", "last quarter", "fragment", frozenset()),
        ("metric", "last quarter", GRAPH_MATCH_SOURCE, frozenset()),
    ],
)
async def test_deep_reasoning_after_a_qualifier_decline_withholds_the_declined_metric(
    tier, residual, match_source, withheld
):
    # Tier 1 declined "last quarter" and Tier 2 found no rows: deep reasoning must not
    # answer with the metric run over its whole period. A structured plan that finds
    # no rows escalates with nothing withheld.
    match = MetricMatch(
        found=True,
        match_count=1,
        metric_id="m1",
        metric_name="revenue",
        match_source=match_source,
        matched_text="revenue",
        residual=residual,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict=f'{{"tiers": ["{tier}"], "operation": "aggregate"}}',
        metric_resolver=_FakeMetricResolver(match_result=match),
        strategy_result=_strategy_result(rows=[], confidence=0.1),
    )
    resp = await env.orch.resolve(_request(f"revenue {residual}".strip()))
    assert resp.result.synthesized_answer == "deep answer"
    assert env.agentic.resolve.await_args.kwargs["withheld_metrics"] == withheld


def _declined_revenue_match() -> MetricMatch:
    return MetricMatch(
        found=True,
        match_count=1,
        metric_id="m1",
        metric_name="revenue",
        match_source="name",
        matched_text="revenue",
        residual="last quarter",
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )


@pytest.mark.asyncio
async def test_deep_reasoning_after_tier_2_raises_still_withholds_the_declined_metric():
    # Tier 1 declined "last quarter", then Tier 2 raised: the execution-error fallback's
    # deep reasoning must keep the decline, as the empty-answer fallback does.
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "aggregate"}',
        metric_resolver=_FakeMetricResolver(match_result=_declined_revenue_match()),
    )
    # A strategy's own error is caught inside the tier, so the tier itself raises here.
    env.orch._structured_query_tier.resolve = AsyncMock(side_effect=RuntimeError("warehouse down"))
    env.knowledge.resolve = AsyncMock(side_effect=RuntimeError("no index"))  # nothing left but deep reasoning
    with structlog.testing.capture_logs() as logs:
        resp = await env.orch.resolve(_request("revenue last quarter"))
    assert _route_log(logs)["outcome"] == "execution-error-fallback"
    assert resp.result.synthesized_answer == "deep answer"
    assert env.agentic.resolve.await_args.kwargs["withheld_metrics"] == frozenset({"m1"})


@pytest.mark.asyncio
async def test_the_execution_error_fallback_to_relevant_documents_keeps_the_withheld_metrics():
    # The fallback's other deep-reasoning call, taken when the document search found a
    # relevant document (the test above takes the one after the remaining tiers).
    env = _build()
    attempts = _TierAttempts(tiers=[Tier.METRIC, Tier.STRUCTURED], withheld_metrics=frozenset({"m1"}))
    await env.orch._execution_error_fallback(
        Tier.METRIC,
        _request("revenue last quarter"),
        "revenue last quarter",
        TraceCollector(),
        composition=_composition(),
        embedding=None,
        model_id=None,
        on_token=None,
        conversation_history=None,
        deadline=None,
        documents_relevant=True,
        error=RuntimeError("warehouse down"),
        attempts=attempts,
    )
    assert env.agentic.resolve.await_args.kwargs["withheld_metrics"] == frozenset({"m1"})


# ── Confident-empty and empty-answer fallback ─────────────────────────────────


@pytest.mark.asyncio
async def test_tier1_empty_answer_is_confident_empty():
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "lookup"}',
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_rows=[],  # executed, zero rows -> confident-empty
    )
    resp = await env.orch.resolve(_request("what was revenue?"))
    assert resp.result.tier == 1
    assert resp.result.result_rows == []
    env.agentic.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_tier2_confident_empty_is_returned():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[], confidence=0.85),  # empty at confidence >= 0.3
    )
    resp = await env.orch.resolve(_request())
    assert resp.result.tier == 2
    assert resp.result.result_rows == []
    env.agentic.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_tier2_low_confidence_empty_falls_back_to_deep_reasoning():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[], confidence=0.1),  # empty below 0.3 -> escalate
    )
    resp = await env.orch.resolve(_request())
    env.agentic.resolve.assert_awaited_once()
    assert resp.result.execution_mode == "deep-reasoning"


@pytest.mark.asyncio
async def test_tier3_no_passage_falls_back_to_deep_reasoning():
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        knowledge_result=_tier3_result(passages=False),  # no relevant passage -> escalate
    )
    resp = await env.orch.resolve(_request("what is the travel policy?"))
    env.agentic.resolve.assert_awaited_once()
    assert resp.result.execution_mode == "deep-reasoning"


# ── Execution-error fallback ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_execution_error_falls_back_to_a_remaining_tier():
    # Tier 1 raises a server-side error; the fallback runs the remaining tiers and
    # Tier 2 answers.
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "lookup"}',
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_side_effect=RuntimeError("cold connection"),
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
    )
    resp = await env.orch.resolve(_request("what was revenue?"))
    assert resp.result.tier == 2  # fell back from metric to structured


@pytest.mark.asyncio
async def test_execution_error_fallback_never_on_access_denied():
    # A deny-all grant makes Tier 1 raise AccessDeniedError, which must propagate.
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "lookup"}',
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_rows=[{"total": 1}],
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
    )
    request = InvokeRequest(query="what was revenue?", namespace="ns1", profile={"allowedMetrics": []})
    with pytest.raises(AccessDeniedError):
        await env.orch.resolve(request)
    env.strategy.resolve.assert_not_awaited()  # no fallback after a denial


# ── Router error, pins, and the route log ─────────────────────────────────────


@pytest.mark.asyncio
async def test_router_error_runs_the_cascade():
    # An unusable verdict ("{}") is a router error; the cascade answers from Tier 1.
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict="{}",
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_rows=[{"total": 42000}],
    )
    trace = TraceCollector()
    with structlog.testing.capture_logs() as logs:
        resp = await env.orch.resolve(_request("what was revenue?"), trace=trace)
    assert env.classifier_llm.calls == 1  # the classifier ran and returned an unusable verdict
    assert resp.result.tier == 1  # the cascade answered
    # A router error still writes one minimal ROUTING_SELECT record (§5.3), with no
    # plan type, so every unpinned request leaves exactly one routing record.
    detail = _routing_step(trace)
    assert detail["planType"] is None
    assert detail["fastPath"] is False
    record = _route_log(logs)
    assert record["outcome"] == "router-error"
    assert record["plan_type"] is None


@pytest.mark.asyncio
async def test_pin_bypasses_the_router():
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "causal"}',  # would be AGENTIC if routed
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
    )
    resp = await env.orch.resolve(_request(options={"tierOverride": 2}))
    assert env.classifier_llm.calls == 0  # the router never ran
    assert resp.result.tier == 2  # the pinned cascade ran Tier 2


@pytest.mark.asyncio
async def test_route_log_records_the_select_fields():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
    )
    trace = TraceCollector()
    await env.orch.resolve(_request(), trace=trace)
    detail = _routing_step(trace)
    assert detail["planType"] == "single_tier"
    assert detail["tiers"] == ["structured"]
    assert detail["fastPath"] is False
    assert detail["relevantDocs"] is False


# ── Preflight rejection mapping ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unknown_namespace_maps_to_namespace_not_found():
    env = _build(verdict='{"tiers": ["structured"]}', exists=False)
    with pytest.raises(NamespaceNotFoundError):
        await env.orch.resolve(_request())
    assert env.classifier_llm.calls == 0  # rejected before any routing work


@pytest.mark.asyncio
async def test_invalid_pin_maps_to_validation_error():
    env = _build(verdict='{"tiers": ["structured"]}')
    with pytest.raises(ValidationError):
        await env.orch.resolve(_request(options={"tierOverride": 9}))
    assert env.classifier_llm.calls == 0


@pytest.mark.asyncio
async def test_gibberish_query_maps_to_query_rejected_error():
    # A GIBBERISH system-preflight verdict becomes a 400 QueryRejectedError carrying
    # the wire rejectionCode, before any model call.
    env = _build(verdict='{"tiers": ["structured"]}', system_preflight=_GibberishPreflight())
    with pytest.raises(QueryRejectedError) as excinfo:
        await env.orch.resolve(_request())
    assert excinfo.value.rejection_code == RejectionCode.GIBBERISH.value
    assert excinfo.value.status_code == 400
    assert env.classifier_llm.calls == 0  # rejected before any routing work


@pytest.mark.asyncio
async def test_pinned_request_skips_the_system_preflight():
    # A pinned caller (tierOverride) gets the cascade unchanged, including its own
    # validation only: the routed path's GIBBERISH rejection must not reach it.
    env = _build(
        verdict='{"tiers": ["structured"]}',
        system_preflight=_GibberishPreflight(),
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
    )
    resp = await env.orch.resolve(_request(options={"tierOverride": 2}))
    assert resp.result.tier == 2
    assert env.classifier_llm.calls == 0


@pytest.mark.asyncio
async def test_a_deep_reasoning_deployment_default_still_routes_a_request_without_mode():
    # Only an explicit request mode is a pin; under a deep-reasoning default an
    # unpinned request is still routed (and its routed tiers stay standard).
    env = _build(verdict='{"tiers": ["structured"], "operation": "lookup"}')
    env.orch._tier3_deep_reasoning_default = True
    await env.orch.resolve(_request())
    assert env.classifier_llm.calls == 1


@pytest.mark.asyncio
async def test_an_explicit_deep_reasoning_mode_is_still_a_pin():
    env = _build(verdict='{"tiers": ["structured"], "operation": "lookup"}')
    await env.orch.resolve(_request(options={"mode": "deep-reasoning"}))
    assert env.classifier_llm.calls == 0


def test_query_rejected_error_to_dict_carries_rejection_code():
    # The wire contract: QueryRejectedError serializes with error_type and a
    # machine-readable rejectionCode at status 400.
    payload = QueryRejectedError("The question is not readable text.").to_dict("rid-1")
    assert payload["error"] == "QueryRejectedError"
    assert payload["rejectionCode"] == "GIBBERISH"
    assert payload["statusCode"] == 400
    assert payload["requestId"] == "rid-1"


# ── Opt-out: most-likely meaning and its interpretation note ──────────────────


@pytest.mark.asyncio
async def test_opt_out_answers_most_likely_meaning_with_note():
    # allowClarification=false: an ambiguous question is answered on its first
    # meaning, and the answer says which one it used.
    verdict = (
        '{"ambiguous": true, "tiers": ["metric"], '
        '"clarification": {"question": "which revenue?", '
        '"options": [{"label": "gross", "query": "gross revenue"}, {"label": "net", "query": "net revenue"}]}}'
    )
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict=verdict,
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_rows=[{"total": 42000}],
    )
    resp = await env.orch.resolve(_request("what was revenue?", options={"allowClarification": False}))
    assert resp.result.clarification is None  # not clarified
    assert resp.result.tier == 1  # answered on the most likely meaning
    assert resp.result.synthesized_answer is not None
    assert resp.result.synthesized_answer.startswith("Answered as:")


@pytest.mark.asyncio
async def test_metric_plan_matches_tier1_on_the_rewritten_query():
    # When an opt-out rewrites the ambiguous question ("what was revenue?" ->
    # "gross revenue"), a METRIC plan must run Tier 1 on the rewritten text, not the
    # request's original text; otherwise the governed metric is matched on the wrong
    # question and the answer claims a filter it did not apply.
    verdict = (
        '{"ambiguous": true, "tiers": ["metric"], '
        '"clarification": {"question": "which revenue?", '
        '"options": [{"label": "gross", "query": "gross revenue"}, {"label": "net", "query": "net revenue"}]}}'
    )
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    resolver = _FakeMetricResolver(match_result=match)
    env = _build(verdict=verdict, metric_resolver=resolver, executor_rows=[{"total": 42000}])
    await env.orch.resolve(_request("what was revenue?", options={"allowClarification": False}))
    assert resolver.match_queries[-1] == "gross revenue"


@pytest.mark.asyncio
async def test_routed_path_rejects_a_malformed_model_override():
    # The routed path must validate options.modelId before routing, the same as the
    # cascade: a malformed id is a 400 ValidationError and no classifier call runs.
    env = _build(verdict='{"tiers": ["structured"]}')
    with pytest.raises(ModelOverrideRefusedError) as excinfo:
        await env.orch.resolve(_request(options={"modelId": "bad id!"}))
    assert excinfo.value.status_code == 400
    assert excinfo.value.error_type == "ValidationError"
    assert env.classifier_llm.calls == 0


# ── Cited document passages on compound and task answers (§3.3) ───────────────

# The classifier verdicts used by the cited-passage and execution-mode tests.
_COMPOUND_STRUCTURED_KNOWLEDGE = (
    '{"tiers": ["structured", "knowledge"], "operation": "lookup", "relation": "independent", '
    '"parts": [{"text": "q3 net revenue", "tiers": ["structured"]}, '
    '{"text": "travel policy", "tiers": ["knowledge"]}]}'
)


@pytest.mark.asyncio
async def test_compound_answer_carries_cited_document_passage():
    # The document part cites [^doc:1]; the joined answer must carry that passage in
    # supportingContent so the doc citation resolves (it was dropped before F12 review).
    classifier = _RoutingLLM(
        default=_COMPOUND_STRUCTURED_KNOWLEDGE,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        knowledge_result=_tier3_result(answer="Economy fares are allowed. [^doc:1]", passages=True),
    )
    resp = await env.orch.resolve(_request("net revenue and travel policy?"))
    # The one document passage is carried, numbered doc:1 as the citation says.
    assert resp.result.supporting_content == [{"chunkId": "c1", "text": "x"}]
    assert "[^doc:1]" in resp.result.synthesized_answer
    assert ("doc", "doc:1") in [(c.source_type, c.source_id) for c in resp.result.citations]


@pytest.mark.asyncio
async def test_task_answer_carries_cited_document_passage():
    # A task answer (per-step fallback, no composer) keeps the step's [^doc:1] tag;
    # its passage must reach supportingContent so the citation points at something.
    top = (
        '{"operation": "multi_step", "relation": "independent", '
        '"parts": [{"text": "q3 net revenue", "tiers": ["structured"]}, '
        '{"text": "travel policy", "tiers": ["knowledge"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    plan = TaskPlan(
        "task_doc",
        (
            SubQuestion("sq1", "What was Q3 net revenue?"),
            SubQuestion("sq2", "What does the travel policy allow?"),
        ),
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        knowledge_result=_tier3_result(answer="Economy fares are allowed. [^doc:1]", passages=True),
        task_planner=_FakePlanner(plan),
        task_composer=None,  # no composer -> the per-step join answer, which keeps [^doc:1]
    )
    resp = await env.orch.resolve(_request("net revenue and travel policy?"))
    assert resp.result.supporting_content == [{"chunkId": "c1", "text": "x"}]
    assert "[^doc:1]" in resp.result.synthesized_answer
    assert ("doc", "doc:1") in [(c.source_type, c.source_id) for c in resp.result.citations]


@pytest.mark.asyncio
async def test_compound_carries_the_passages_of_an_untagged_part():
    # Synthesis without composition writes no [^doc:n] tags; the compound answer
    # must still carry and cite the passages that part was written from.
    classifier = _RoutingLLM(
        default=_COMPOUND_STRUCTURED_KNOWLEDGE,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        knowledge_result=_tier3_result(answer="Economy fares are allowed.", passages=True),
    )
    resp = await env.orch.resolve(_request("net revenue and travel policy?"))
    assert resp.result.supporting_content == [{"chunkId": "c1", "text": "x"}]
    assert ("doc", "doc:1") in [(c.source_type, c.source_id) for c in resp.result.citations]


@pytest.mark.asyncio
async def test_compound_does_not_carry_the_passages_of_a_guardrail_blocked_part():
    # A blocked part's answer is the withheld message; the passages behind the
    # blocked answer must not reach the compound response as cited sources.
    classifier = _RoutingLLM(
        default=_COMPOUND_STRUCTURED_KNOWLEDGE,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    blocked = dataclasses.replace(_tier3_result(answer="Withheld.", passages=True), guardrail_blocked=True)
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        knowledge_result=blocked,
    )
    resp = await env.orch.resolve(_request("net revenue and travel policy?"))
    assert not resp.result.supporting_content
    assert "doc" not in [c.source_type for c in (resp.result.citations or [])]


@pytest.mark.asyncio
async def test_compound_no_source_and_clarify_answers_carry_namespace_and_principal():
    # These answers are built without a tier assembler; the rationale panel reads
    # the namespace and principal from metadata, so they must be filled.
    classifier = _RoutingLLM(
        default=_COMPOUND_STRUCTURED_KNOWLEDGE,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        knowledge_result=_tier3_result(answer="Economy fares are allowed.", passages=True),
    )
    request = _request("net revenue and travel policy?")
    request.profile["email"] = "alice@example.com"
    compound = await env.orch.resolve(request)
    assert compound.result.metadata["namespace"] == request.namespace
    assert compound.result.metadata["principal"] == "alice@example.com"
    assert compound.result.metadata["modelId"]

    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        composition=_composition(structured=False, unstructured=False),
    )
    no_source = await env.orch.resolve(_request("how many orders shipped?"))
    assert no_source.result.metadata["namespace"] == request.namespace
    assert "modelId" not in no_source.result.metadata  # no answering model wrote it


# ── An authorization denial in a part/step fails the whole request (§6) ───────


def _deny_all() -> dict:
    """A deny-all metric grant: Tier 1 raises AccessDeniedError for any metric."""
    return {"allowedMetrics": []}


@pytest.mark.asyncio
async def test_compound_part_access_denied_fails_whole_request():
    # A compound part routed to Tier 1 under a deny-all grant raises
    # AccessDeniedError; it must fail the whole request, not become a note (§6).
    top = (
        '{"tiers": ["metric", "knowledge"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "revenue figure", "tiers": ["metric"]}, '
        '{"text": "travel policy", "tiers": ["knowledge"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "revenue": '{"tiers": ["metric"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_rows=[{"total": 1}],
    )
    request = InvokeRequest(query="revenue and travel policy?", namespace="ns1", profile=_deny_all())
    with pytest.raises(AccessDeniedError):
        await env.orch.resolve(request)


@pytest.mark.asyncio
async def test_denied_compound_part_streams_none_of_its_steps():
    # The denied part's Tier 1 steps (a firewall or authorize step names what the
    # caller may not read) must never be streamed: each part records into its own
    # unstreamed trace, absorbed into the request trace only when no part was denied.
    top = (
        '{"tiers": ["metric", "knowledge"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "revenue figure", "tiers": ["metric"]}, '
        '{"text": "travel policy", "tiers": ["knowledge"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "revenue": '{"tiers": ["metric"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_rows=[{"total": 1}],
    )
    streamed: list[str] = []

    async def on_record(step) -> None:
        streamed.append(step.step)

    trace = TraceCollector(on_record=on_record)
    request = InvokeRequest(query="revenue and travel policy?", namespace="ns1", profile=_deny_all())
    with pytest.raises(AccessDeniedError):
        await env.orch.resolve(request, trace=trace)
    await trace.flush()
    assert not [s for s in streamed if s.startswith("t1.")], streamed


@pytest.mark.asyncio
async def test_allowed_compound_parts_steps_reach_the_request_trace():
    top = (
        '{"tiers": ["knowledge"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "travel policy", "tiers": ["knowledge"]}, '
        '{"text": "leave policy", "tiers": ["knowledge"]}]}'
    )
    classifier = _RoutingLLM(default=top, by_question={"policy": '{"tiers": ["knowledge"], "operation": "lookup"}'})
    env = _build(classifier_llm=classifier, composition=_composition(structured=False, unstructured=True))
    trace = TraceCollector()
    await env.orch.resolve(InvokeRequest(query="travel and leave policy?", namespace="ns1"), trace=trace)
    assert sum(1 for s in trace.steps if s.step == StepId.ROUTING_SELECT) >= 3  # the request's and each part's


@pytest.mark.asyncio
async def test_task_step_access_denied_fails_whole_request():
    # A task step routed to Tier 1 under a deny-all grant raises AccessDeniedError;
    # it must fail the whole request (§6).
    top = (
        '{"operation": "multi_step", "relation": "dependent", '
        '"parts": [{"text": "lowest area", "tiers": ["metric"]}, '
        '{"text": "its manager", "tiers": ["structured"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "revenue": '{"tiers": ["metric"], "operation": "lookup"}',
            "manages": '{"tiers": ["structured"], "operation": "lookup"}',
        },
    )
    plan = TaskPlan(
        "task_denied",
        (
            SubQuestion("sq1", "Which area had the lowest revenue?"),
            SubQuestion("sq2", "Who manages the area?", depends_on=("sq1",)),
        ),
    )
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        classifier_llm=classifier,
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_rows=[{"total": 1}],
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
        task_planner=_FakePlanner(plan),
        task_composer=_FakeComposer(),
    )
    request = InvokeRequest(query="lowest area and its manager?", namespace="ns1", profile=_deny_all())
    with pytest.raises(AccessDeniedError):
        await env.orch.resolve(request)


# ── Route log outcome per plan kind, and the trace's full §5.3 field set ──────


@pytest.mark.asyncio
async def test_route_log_outcome_tier_answered():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
    )
    with structlog.testing.capture_logs() as logs:
        await env.orch.resolve(_request())
    record = _route_log(logs)
    assert record["outcome"] == "structured"
    assert record["error_kind"] is None
    assert record["task_id"] is None


@pytest.mark.asyncio
async def test_route_log_outcome_confident_empty():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[], confidence=0.85),  # empty at confidence >= 0.3
    )
    with structlog.testing.capture_logs() as logs:
        await env.orch.resolve(_request())
    assert _route_log(logs)["outcome"] == "confident-empty"


@pytest.mark.asyncio
async def test_route_log_outcome_empty_answer_fallback():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[], confidence=0.1),  # empty below 0.3 -> deep reasoning
    )
    with structlog.testing.capture_logs() as logs:
        await env.orch.resolve(_request())
    assert _route_log(logs)["outcome"] == "empty-answer-fallback"


@pytest.mark.asyncio
async def test_route_log_outcome_execution_error_fallback_carries_error_kind():
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "lookup"}',
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_side_effect=RuntimeError("cold connection"),
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
    )
    with structlog.testing.capture_logs() as logs:
        await env.orch.resolve(_request("what was revenue?"))
    record = _route_log(logs)
    assert record["outcome"] == "execution-error-fallback"
    # The executor's RuntimeError is wrapped as a DataSourceUnavailableError (5xx)
    # before the fallback; that wrapped kind is what the outcome record carries.
    assert record["error_kind"] == "DataSourceUnavailableError"


@pytest.mark.asyncio
async def test_a_failure_in_the_structured_plans_deep_reasoning_escalation_reruns_neither():
    # Tier 2 trusts nothing, so the structured plan runs deep reasoning, which raises:
    # the fallback must run neither Tier 2 nor deep reasoning again.
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        composition=_composition(structured=True, unstructured=True),
        strategy_result=None,
        knowledge_result=_tier3_result(answer="An answer from the documents.", passages=True),
    )
    env.agentic.resolve.side_effect = RuntimeError("deep reasoning failed")
    with structlog.testing.capture_logs() as logs:
        resp = await env.orch.resolve(_request())
    # A routed structured plan runs the writer, then the SQL agent once; neither again.
    assert env.strategy.resolve.await_count == 1
    assert env.deep_strategy.resolve.await_count == 1
    assert env.agentic.resolve.await_count == 1
    assert resp.result.synthesized_answer == "An answer from the documents."
    fallback = next(e for e in logs if e.get("event") == "routing_execution_error_fallback")
    assert fallback["deep_reasoning_raised"] is True


@pytest.mark.asyncio
async def test_an_empty_compound_part_does_not_escalate_to_deep_reasoning():
    # A part whose Tier 2 trusts nothing returns its empty answer: deep reasoning
    # would outlast the parts' shared budget.
    classifier = _RoutingLLM(
        default=_COMPOUND_STRUCTURED_KNOWLEDGE,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=None,
        knowledge_result=_tier3_result(answer="Travel is reimbursed.", passages=True),
    )
    await env.orch.resolve(_request("net revenue and travel policy?"))
    env.agentic.resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_metric_plans_fallback_tier3_gets_the_query_embedding():
    # A metric plan can end in Tier 3 (here: the metric's query fails, Tier 2 trusts
    # nothing): that Tier 3 must still search with the router's embedding.
    match = MetricMatch(
        found=True,
        metric_name="revenue",
        match_count=1,
        sql_template="SELECT sum(amount) AS total FROM orders",
        columns=["total"],
        data_source_id="ds-orders",
    )
    env = _build(
        verdict='{"tiers": ["metric"], "operation": "lookup"}',
        composition=_composition(structured=True, unstructured=True),
        metric_resolver=_FakeMetricResolver(match_result=match),
        executor_side_effect=RuntimeError("cold connection"),
        knowledge_result=_tier3_result(answer="From the documents.", passages=True),
    )
    await env.orch.resolve(_request("what was revenue?"))
    assert env.knowledge.resolve.await_args.kwargs["embedding"] is not None


@pytest.mark.asyncio
async def test_a_structured_only_namespace_skips_tier3_vector_search_on_the_routed_path():
    # The routed twin of the cascade's structured-only gating
    # (TestSourceCompositionGating.test_structured_only_skips_tier3_vector): a
    # DATABASE-only namespace (no unstructured source) has no chunk index, so the
    # routed Tier 3 must receive embedding=None and its vector-search sub-step
    # self-skips, while graph traversal and synthesis still run. Without this, a
    # regression dropping the skip on the routed path is caught by no test.
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        composition=_composition(structured=True, unstructured=False),
    )
    await env.orch.resolve(_request("describe the overall domain"))
    assert env.knowledge.resolve.await_args.kwargs["embedding"] is None


def test_a_graph_only_namespace_allows_metric_plans_when_graph_tier1_is_configured():
    # The cascade answers metric questions through graph Tier 1 there, so the router may too.
    graph_only = SourceComposition(
        has_structured_source=True,
        has_unstructured_source=False,
        structured_backends=frozenset({StructuredBackend.RDF_SPARQL}),
    )
    env = _build(verdict='{"tiers": ["metric"]}')
    assert Tier.METRIC not in env.orch._composition_allowed_tiers(graph_only)
    env.orch._graph_tier1 = object()
    assert Tier.METRIC in env.orch._composition_allowed_tiers(graph_only)


_GRAPH_ONLY = SourceComposition(
    has_structured_source=True,
    has_unstructured_source=False,
    structured_backends=frozenset({StructuredBackend.RDF_SPARQL}),
)


def _graph_tier1_answers(env, answers: bool) -> list[str]:
    """Stand graph Tier 1 in for the Tier-1 routes: an answer (tier 1) or a decline; returns the questions read."""
    read: list[str] = []

    async def routes(request, gating, *_args, **_kwargs):
        read.append(request.query)
        assert not gating.skip_tier1
        if not answers:
            return None, None, None, None
        return env.orch._empty_result_response(TraceCollector(), tier=1), None, None, None

    env.orch._graph_tier1 = object()
    env.orch._run_tier1_routes = routes
    return read


@pytest.mark.asyncio
async def test_graph_tier1_runs_first_on_a_graph_namespace_for_a_structured_plan():
    # A segments-only graph namespace has no governed SQL metric, so the router planned Tier 2
    # and graph Tier 1 never ran: "How many households have YouTube above 0.8?" got no count.
    env = _build(verdict='{"tiers": ["structured"], "operation": "lookup"}', composition=_GRAPH_ONLY)
    read = _graph_tier1_answers(env, answers=True)
    resp = await env.orch.resolve(_request("How many households have YouTube above 0.8?"))
    assert read == ["How many households have YouTube above 0.8?"]
    assert resp.result.tier == 1


_GRAPH_AND_DOCUMENTS = SourceComposition(
    has_structured_source=True,
    has_unstructured_source=True,
    structured_backends=frozenset({StructuredBackend.RDF_SPARQL}),
)


@pytest.mark.parametrize(
    "tiers, plan",
    [('["knowledge"]', "single_tier"), ('["structured"], "complex": true', "agentic")],
    ids=["knowledge", "agentic"],
)
@pytest.mark.asyncio
async def test_graph_tier1_never_preempts_a_knowledge_or_deep_reasoning_plan(tiers, plan):
    env = _build(verdict='{"tiers": ' + tiers + ', "operation": "lookup"}', composition=_GRAPH_AND_DOCUMENTS)
    read = _graph_tier1_answers(env, answers=True)
    with structlog.testing.capture_logs() as logs:
        await env.orch.resolve(_request("How many households have YouTube above 0.8?"))
    assert read == []
    assert _route_logs(logs)[0]["plan_type"] == plan


@pytest.mark.asyncio
async def test_graph_tier1_does_not_run_first_on_a_namespace_without_a_graph_source():
    sql_only = SourceComposition(
        has_structured_source=True,
        has_unstructured_source=False,
        structured_backends=frozenset({StructuredBackend.SQL}),
    )
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        composition=sql_only,
        strategy_result=_strategy_result(rows=[{"n": "3"}], confidence=0.85),
    )
    read = _graph_tier1_answers(env, answers=True)
    await env.orch.resolve(_request("How many households have YouTube above 0.8?"))
    assert read == []


@pytest.mark.asyncio
async def test_graph_tier1_does_not_run_first_for_a_compound_part():
    compound = (
        '{"tiers": ["structured"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "households with YouTube", "tiers": ["structured"]}, '
        '{"text": "households with Netflix", "tiers": ["structured"]}]}'
    )
    env = _build(
        verdict=compound,
        composition=_GRAPH_ONLY,
        strategy_result=_strategy_result(rows=[{"n": "3"}], confidence=0.85),
    )
    read = _graph_tier1_answers(env, answers=True)
    await env.orch.resolve(_request("How many households have YouTube, and how many have Netflix?"))
    assert read == []


class _GraphTier1:
    """A graph Tier 1 that answers every question it reads, and records it."""

    def __init__(self, env) -> None:
        self.env, self.read = env, []

    async def resolve(self, request, *_args, **_kwargs):
        self.read.append(request.query)
        return GraphOutcome(response=self.env.orch._empty_result_response(TraceCollector(), tier=1))


@pytest.mark.asyncio
async def test_graph_tier1_runs_first_without_governed_tier1_wired():
    # With no governed Tier 1, the graph route stands in for it; the graph-first pass must reach it.
    env = _build(verdict='{"tiers": ["structured"], "operation": "lookup"}', composition=_GRAPH_ONLY)
    graph = _GraphTier1(env)
    env.orch._governed_tier1, env.orch._graph_tier1 = None, graph
    env.orch.guard_unvalidated_answer = AsyncMock(side_effect=lambda response, *_args: response)
    resp = await env.orch.resolve(_request("How many households have YouTube above 0.8?"))
    assert graph.read == ["How many households have YouTube above 0.8?"]
    assert resp.result.tier == 1


@pytest.mark.asyncio
async def test_a_metric_plan_on_a_graph_namespace_reads_tier1_once():
    env = _build(verdict='{"tiers": ["metric"], "operation": "lookup"}', composition=_GRAPH_ONLY)
    read = _graph_tier1_answers(env, answers=False)
    await env.orch.resolve(_request("How many households have YouTube above 0.8?"))
    assert read == ["How many households have YouTube above 0.8?"]


@pytest.mark.asyncio
async def test_without_graph_tier1_a_graph_namespace_runs_only_its_plan():
    env = _build(verdict='{"tiers": ["structured"], "operation": "lookup"}', composition=_GRAPH_ONLY)
    read = _graph_tier1_answers(env, answers=True)
    env.orch._graph_tier1 = None
    await env.orch.resolve(_request("How many households have YouTube above 0.8?"))
    assert read == []


@pytest.mark.asyncio
async def test_graph_tier1_first_never_preempts_a_clarification_or_its_reply():
    clarify = (
        '{"ambiguous": true, "tiers": ["structured"], "clarification": {"question": "which households?", '
        '"options": [{"label": "a", "query": "households with YouTube above 0.8"}, '
        '{"label": "b", "query": "households with Netflix above 0.8"}]}}'
    )
    env = _build(verdict=clarify, composition=_GRAPH_ONLY)
    read = _graph_tier1_answers(env, answers=True)
    resp = await env.orch.resolve(_request("How many streaming households?"))
    assert read == []
    assert resp.result.clarification is not None
    opted = await env.orch.resolve(_request("How many streaming households?", options={"allowClarification": False}))
    assert read == []
    assert opted.result.clarification is None


@pytest.mark.asyncio
async def test_a_question_graph_tier1_declines_still_runs_the_plan():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        composition=_GRAPH_ONLY,
        strategy_result=_strategy_result(rows=[{"n": "3"}], confidence=0.85),
    )
    read = _graph_tier1_answers(env, answers=False)
    trace = TraceCollector()
    resp = await env.orch.resolve(_request("Which genres are related to sports?"), trace=trace)
    assert read[:1] == ["Which genres are related to sports?"]
    assert resp.result.tier != 1
    declined = [s.detail for s in trace.steps if s.status == "as_asked_declined"]
    assert declined == [{"asAsked": True, "reason": "graph_first"}]


@pytest.mark.asyncio
async def test_a_routed_knowledge_plan_gets_the_metric_catalog_like_the_cascade():
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        composition=_composition(structured=True, unstructured=True),
        knowledge_result=_tier3_result(answer="An answer.", passages=True),
    )
    env.orch._metric_resolver.list_all = lambda _ns: [{"name": "revenue", "displayName": "Revenue"}]
    await env.orch.resolve(_request("what does the travel policy say?"))
    assert env.knowledge.resolve.await_args.kwargs["catalog_summary"]


@pytest.mark.asyncio
async def test_a_metric_registry_error_does_not_cost_a_deep_reasoning_answer():
    env = _build(verdict='{"tiers": ["knowledge"], "operation": "lookup", "complex": true}')

    def broken(_ns):
        raise RuntimeError("registry down")

    env.orch._metric_resolver.list_all = broken
    resp = await env.orch.resolve(_request("why did revenue fall?"))
    assert resp.result.synthesized_answer == "deep answer"


@pytest.mark.asyncio
async def test_route_log_compound_carries_task_id():
    classifier = _RoutingLLM(
        default=_COMPOUND_STRUCTURED_KNOWLEDGE,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        knowledge_result=_tier3_result(answer="A policy answer.", passages=True),
    )
    with structlog.testing.capture_logs() as logs:
        await env.orch.resolve(_request("net revenue and travel policy?"))
    top = [r for r in _route_logs(logs) if r["outcome"] == "compound"]
    assert len(top) == 1
    assert top[0]["task_id"] is not None and top[0]["task_id"].startswith("task_")


@pytest.mark.asyncio
async def test_route_log_task_carries_task_id():
    top = (
        '{"operation": "multi_step", "relation": "dependent", '
        '"parts": [{"text": "lowest region", "tiers": ["structured"]}, '
        '{"text": "its manager", "tiers": ["structured"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "region": '{"tiers": ["structured"], "operation": "lookup"}',
            "manages": '{"tiers": ["structured"], "operation": "lookup"}',
        },
    )
    plan = TaskPlan(
        "task_fixed",
        (
            SubQuestion("sq1", "Which region had the lowest Q3 net revenue?"),
            SubQuestion("sq2", "Who manages {sq1}?", depends_on=("sq1",)),
        ),
    )
    env = _build(
        classifier_llm=classifier,
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
        task_planner=_FakePlanner(plan),
        task_composer=_FakeComposer(),
    )
    with structlog.testing.capture_logs() as logs:
        await env.orch.resolve(_request("which region is lowest and who manages it?"))
    task = [r for r in _route_logs(logs) if r["outcome"] == "task"]
    assert len(task) == 1
    assert task[0]["task_id"] == "task_fixed"


@pytest.mark.asyncio
async def test_routing_select_trace_has_full_5_3_field_set():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
    )
    trace = TraceCollector()
    await env.orch.resolve(_request(), trace=trace)
    detail = _routing_step(trace)
    assert set(detail) == {
        "planType",
        "tiers",
        "intentTiers",
        "operation",
        "complex",
        "exhaustive",
        "ambiguous",
        "relation",
        "relationOverturned",
        "concepts",
        "relevantDocs",
        "topScore",
        "entitiesKept",
        "reconcileDropped",
        "fastPath",
        "parts",
    }


# ── executionMode on compound/task, clarify and no-source (§3.1) ──────────────


@pytest.mark.asyncio
async def test_compound_execution_mode_is_deep_reasoning_when_a_part_ran_the_loop():
    # One part is a causal (AGENTIC) question that runs the deep-reasoning loop, so
    # the joined answer is labelled deep-reasoning even though the join ran no loop.
    top = (
        '{"tiers": ["structured", "knowledge"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "q3 net revenue", "tiers": ["structured"]}, '
        '{"text": "why did sales drop", "tiers": ["knowledge"]}]}'
    )
    classifier = _RoutingLLM(
        default=top,
        by_question={
            "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
            "drop": '{"tiers": ["knowledge"], "operation": "causal"}',
        },
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
    )
    resp = await env.orch.resolve(_request("net revenue and why did sales drop?"))
    assert resp.result.execution_mode == "deep-reasoning"


@pytest.mark.asyncio
async def test_compound_parts_with_a_complete_verdict_are_not_classified_again():
    # The question's classification gave each part one tier and an operation, so
    # the parts are planned from it: one classifier call for the whole request, and
    # a causal part still runs deep reasoning.
    top = (
        '{"tiers": ["structured", "knowledge"], "operation": "lookup", "relation": "independent", '
        '"parts": [{"text": "q3 net revenue", "tiers": ["structured"], "operation": "lookup"}, '
        '{"text": "why did sales drop", "tiers": ["knowledge"], "operation": "causal"}]}'
    )
    classifier = _RoutingLLM(default=top)
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_strategy_result(rows=[{"region": "West"}], confidence=0.85),
    )
    resp = await env.orch.resolve(_request("net revenue and why did sales drop?"))
    assert classifier.calls == 1
    env.agentic.resolve.assert_awaited_once()
    assert resp.result.execution_mode == "deep-reasoning"


@pytest.mark.asyncio
async def test_clarify_and_no_source_carry_standard_execution_mode():
    clarify_verdict = (
        '{"ambiguous": true, "tiers": ["metric"], '
        '"clarification": {"question": "which revenue?", '
        '"options": [{"label": "gross", "query": "gross revenue"}, {"label": "net", "query": "net revenue"}]}}'
    )
    env = _build(verdict=clarify_verdict)
    resp = await env.orch.resolve(_request("what was revenue?"))
    assert resp.result.clarification is not None
    assert resp.result.execution_mode == "standard"

    env2 = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        composition=_composition(structured=False, unstructured=False),  # no DB and no documents -> NO_SOURCE
    )
    resp2 = await env2.orch.resolve(_request("how many orders shipped?"))
    assert resp2.result.outcome_code == "NO_ANSWERING_SOURCE"
    assert resp2.result.execution_mode == "standard"


# ── Nested options, one language lookup, and fail-open preflight (§5) ─────────


def test_nested_options_drops_pins_mode_reply_and_dimensions():
    # A sub-question routes on its own, so the top request's reply, dimensions, pins
    # AND mode are dropped; execution tuning is kept.
    opts = {
        "mode": "deep-reasoning",
        "tierOverride": 2,
        "startTier": 2,
        "answersClarification": True,
        "dimensions": {"region": "West"},
        "strategy": "ontop",
        "modelId": "m1",
    }
    nested = Orchestrator._nested_options(opts)
    assert nested == {"strategy": "ontop", "modelId": "m1"}


@pytest.mark.asyncio
async def test_namespace_language_is_looked_up_once_per_request():
    # The namespace language is computed once and threaded through preflight and
    # plan execution, not looked up again per tier.
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
        language="en",
    )
    await env.orch.resolve(_request())
    assert env.sources.language_calls == 1


class _RaisingPreflight:
    """A system preflight whose check itself raises (must fail open, §8)."""

    async def check_request(self, *_a, **_k):
        raise RuntimeError("preflight blew up")


@pytest.mark.asyncio
async def test_system_preflight_failure_fails_open():
    # A preflight that raises must not block the request: routing proceeds.
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}',
        strategy_result=_strategy_result(rows=[{"id": "1"}], confidence=0.85),
        system_preflight=_RaisingPreflight(),
    )
    resp = await env.orch.resolve(_request())
    assert resp.result.tier == 2  # the request was answered, not rejected


class _SlowDeep:
    """A deep-reasoning retriever that takes a while and records whether it finished or was cancelled."""

    def __init__(self, delay: float = 0.05) -> None:
        self.delay = delay
        self.started = 0
        self.finished = 0
        self.cancelled = 0

    async def resolve(self, *args, **kwargs):
        self.started += 1
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        self.finished += 1
        return _tier3_result(answer="deep answer")


def _knowledge_env(knowledge_result):
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        composition=_composition(structured=False, unstructured=True),
        knowledge_result=knowledge_result,
    )
    slow = _SlowDeep()
    env.orch._agentic_retriever = slow
    return env, slow


@pytest.mark.asyncio
async def test_a_hedged_document_answer_uses_the_deep_reasoning_run_started_alongside_it():
    env, slow = _knowledge_env(_tier3_result(answer="partly", insufficient_context=True))
    trace = TraceCollector()
    resp = await env.orch.resolve(_request("when did it happen?"), trace=trace)
    assert resp.result.synthesized_answer == "deep answer"
    assert (slow.started, slow.finished) == (1, 1)
    # The answer keeps the request's routing record.
    assert any(isinstance(s.detail, dict) and s.detail.get("planType") for s in resp.result.trace)


@pytest.mark.asyncio
async def test_a_kept_document_answer_cancels_the_speculative_run():
    env, slow = _knowledge_env(_tier3_result(answer="the standard answer"))
    tokens: list[str] = []

    async def on_token(t: str) -> None:
        tokens.append(t)

    resp = await env.orch.resolve(_request("when did it happen?"), on_token=on_token)
    assert resp.result.synthesized_answer == "the standard answer"
    assert slow.finished == 0
    assert "deep answer" not in "".join(tokens)


@pytest.mark.asyncio
async def test_with_speculation_off_deep_reasoning_waits_for_the_hedge():
    env, slow = _knowledge_env(_tier3_result(answer="the standard answer"))
    env.orch._speculative_deep_reasoning = False
    await env.orch.resolve(_request("when did it happen?"))
    assert slow.started == 0


@pytest.mark.asyncio
async def test_a_cancelled_speculative_run_leaves_the_request_usage_complete():
    from coa_serve.llm_usage import LlmUsageTracker, bind_tracker, current_tracker

    class _CallingDeep(_SlowDeep):
        async def resolve(self, *args, **kwargs):
            tracker = current_tracker()
            assert tracker is not None
            tracker.register_call("converse", "m")  # a Bedrock call still in flight when cancelled
            return await super().resolve(*args, **kwargs)

    env, _ = _knowledge_env(_tier3_result(answer="the standard answer"))
    env.orch._agentic_retriever = _CallingDeep()
    standard = env.knowledge.resolve.return_value

    async def slow_standard(*args, **kwargs):
        await asyncio.sleep(0.01)  # the speculative run has started and made its call
        return standard

    env.knowledge.resolve = AsyncMock(side_effect=slow_standard)
    tracker = LlmUsageTracker()
    with bind_tracker(tracker):
        resp = await env.orch.resolve(_request("when did it happen?"))
    assert resp.result.synthesized_answer == "the standard answer"
    assert tracker.snapshot().complete is True


@pytest.mark.asyncio
async def test_a_kept_speculative_run_adds_its_usage_to_the_request():
    from coa_serve.llm_usage import LlmUsageTracker, bind_tracker, current_tracker

    class _CountingDeep(_SlowDeep):
        async def resolve(self, *args, **kwargs):
            tracker = current_tracker()
            handle = tracker.register_call("converse", "m")
            tracker.complete_call(handle, 11, 4)
            return await super().resolve(*args, **kwargs)

    env, _ = _knowledge_env(_tier3_result(answer="partly", insufficient_context=True))
    env.orch._agentic_retriever = _CountingDeep()
    tracker = LlmUsageTracker()
    with bind_tracker(tracker):
        resp = await env.orch.resolve(_request("when did it happen?"))
    assert resp.result.synthesized_answer == "deep answer"
    snapshot = tracker.snapshot()
    assert (snapshot.input_tokens, snapshot.output_tokens, snapshot.complete) == (11, 4, True)


def test_speculative_bedrock_calls_use_their_own_executor():
    import asyncio as _asyncio

    from coa_serve.clients import bedrock

    assert bedrock._executor() is bedrock._EXECUTOR

    async def inner():
        bedrock.mark_speculative()
        return bedrock._executor()

    async def outer():
        chosen = await _asyncio.create_task(inner())
        return chosen, bedrock._executor()

    chosen, after = _asyncio.run(outer())
    assert chosen is bedrock._SPECULATIVE_EXECUTOR
    assert after is bedrock._EXECUTOR


@pytest.mark.asyncio
async def test_a_follow_up_in_a_session_runs_as_the_rewritten_question():
    # "and in 1997?" only makes sense with the earlier turn; the SQL writer never sees
    # the conversation, so the classifier's stand-alone rewrite is what the tiers answer.
    rewritten = "How many accounts were opened in Litomerice in 1997?"
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup", "resolved_query": "' + rewritten + '"}',
        strategy_result=_strategy_result(rows=[{"n": "12"}], confidence=0.85),
    )
    asked: list[str] = []

    async def fake_resolve(query, namespace, context, *, option, tier3_follows=True, structured_backends=None):  # noqa: ARG001
        asked.append(query)
        return _strategy_result(rows=[{"n": "12"}], confidence=0.85)

    env.orch._structured_query_tier.resolve = fake_resolve
    history = [{"role": "user", "content": "How many accounts were opened in Litomerice in 1996?"}]
    resp = await env.orch.resolve(_request("and in 1997?"), conversation_history=history)
    assert asked == [rewritten]
    assert resp.result.tier == 2


class _AnswersOnly(_FakeMetricResolver):
    """A Tier-1 resolver that matches one question, word for word, and declines every other."""

    def __init__(self, question: str, match: MetricMatch) -> None:
        super().__init__(match_result=match)
        self._question = question

    async def match(self, _query, _namespace, _permitted=None, *, compose_fragments=False) -> MetricMatch:  # noqa: ARG002
        self.match_queries.append(_query)
        return self._match if _query == self._question else MetricMatch(found=False)


_BIG_SPENDERS = MetricMatch(
    found=True,
    metric_name="big_spenders",
    match_count=1,
    sql_template="SELECT COUNT(*) AS n FROM customers",
    columns=["n"],
    data_source_id="ds-shop",
)


@pytest.mark.parametrize("tiers", ['["metric"]', '["structured"]', '["knowledge"]'])
@pytest.mark.asyncio
async def test_a_question_tier1_answers_as_asked_is_not_rewritten_from_history(tiers):
    # "Big spenders in Denver?" stands alone. The classifier, reading the earlier turn,
    # rewrote it to "...who spent more than 500?" and Tier 1 answered that: 0, not 4.
    asked = "Big spenders in Denver?"
    verdict = (
        '{"tiers": '
        + tiers
        + ', "operation": "lookup", "resolved_query": "Big spenders in Denver who spent more than 500?"}'
    )
    resolver = _AnswersOnly(asked, _BIG_SPENDERS)
    env = _build(verdict=verdict, metric_resolver=resolver, executor_rows=[{"n": 4}])
    history = [{"role": "user", "content": "Big spenders in Seattle who spent more than 500?"}]
    resp = await env.orch.resolve(_request(asked), conversation_history=history)
    assert resolver.match_queries[0] == asked
    assert resp.result.tier == 1
    assert not (resp.result.synthesized_answer or "").startswith("Answered as:")


@pytest.mark.parametrize(
    "asked",
    [
        "and big spenders?",
        "What about big spenders?",
        "How about big spenders?",
        "Big spenders too?",
        "Same with big spenders?",
        "Only big spenders?",
        "Big spenders as well.",
        "Also big spenders?",
        "Same for big spenders?",
        "Big spenders instead?",
        "Big spenders too!",
        "Same thing for big spenders?",
        "And what about big spenders?",
        "And how about big spenders?",
        "And the ones who spent over 500?",
        "Also those whose total is over 500?",
        "And also what about big spenders?",
        "And the ones you know who left?",
        "And the top 3 who spent most?",
    ],
)
@pytest.mark.asyncio
async def test_a_follow_up_cue_keeps_the_rewrite_even_when_tier1_matches_as_asked(asked):
    # "and big spenders?" after a Denver question means big spenders in Denver; Tier 1 would
    # match the bare words and drop the city.
    rewritten = "How many big spenders in Denver?"
    verdict = '{"tiers": ["metric"], "operation": "lookup", "resolved_query": "' + rewritten + '"}'
    resolver = _AnswersOnly(asked, _BIG_SPENDERS)
    env = _build(verdict=verdict, metric_resolver=resolver, executor_rows=[{"n": 4}])
    history = [{"role": "user", "content": "How many customers in Denver spent more than 500?"}]
    await env.orch.resolve(_request(asked), conversation_history=history)
    assert asked not in resolver.match_queries
    assert rewritten in resolver.match_queries


@pytest.mark.parametrize(
    "asked",
    [
        "So how many big spenders in Denver?",
        "Now how many big spenders in Denver?",
        "How many big spenders are there then?",
        "Only customers in Denver spent over 500, how many?",
        "Also, how many customers in Denver spent more than 500?",
        "How many big spenders were returned instead?",
        "Which big spenders are in Denver as well?",
        "How many big spenders and orders in Denver?",
        "And, which big spenders are in Denver?",
        "Also customers in Denver, who spent over 500?",
        "And tell me which customers spent most?",
        "And also show me who spent over 500?",
        "Also list which customers spent most?",
        "And show who ordered?",
        "And count which customers?",
        "And for which customers?",
        "And by whom?",
        "Do you know who spent over 500 too?",
        "And customers who ordered what?",
    ],
)
@pytest.mark.asyncio
async def test_a_complete_question_with_a_conversational_word_still_answers_as_asked(asked):
    verdict = '{"tiers": ["metric"], "operation": "lookup", "resolved_query": "Big spenders in Denver over 500?"}'
    resolver = _AnswersOnly(asked, _BIG_SPENDERS)
    env = _build(verdict=verdict, metric_resolver=resolver, executor_rows=[{"n": 4}])
    history = [{"role": "user", "content": "Big spenders in Seattle over 500?"}]
    await env.orch.resolve(_request(asked), conversation_history=history)
    assert resolver.match_queries[0] == asked


@pytest.mark.asyncio
async def test_a_follow_up_tier1_cannot_answer_as_asked_still_runs_rewritten():
    rewritten = "Big spenders in Denver?"
    verdict = '{"tiers": ["metric"], "operation": "lookup", "resolved_query": "' + rewritten + '"}'
    resolver = _AnswersOnly(rewritten, _BIG_SPENDERS)
    env = _build(verdict=verdict, metric_resolver=resolver, executor_rows=[{"n": 4}])
    history = [{"role": "user", "content": "Big spenders in Seattle?"}]
    resp = await env.orch.resolve(_request("and in Denver?"), conversation_history=history)
    assert rewritten in resolver.match_queries
    assert resp.result.tier == 1
    assert (resp.result.synthesized_answer or "").startswith("Answered as:")


@pytest.mark.asyncio
async def test_without_history_a_stray_rewrite_is_ignored():
    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup", "resolved_query": "something else"}',
        strategy_result=_strategy_result(rows=[{"n": "9"}], confidence=0.85),
    )
    asked: list[str] = []

    async def fake_resolve(query, namespace, context, *, option, tier3_follows=True, structured_backends=None):  # noqa: ARG001
        asked.append(query)
        return _strategy_result(rows=[{"n": "9"}], confidence=0.85)

    env.orch._structured_query_tier.resolve = fake_resolve
    await env.orch.resolve(_request("How many accounts were opened in Litomerice in 1996?"))
    assert asked == ["How many accounts were opened in Litomerice in 1996?"]


@pytest.mark.asyncio
async def test_a_namespace_known_to_have_no_source_gets_no_source_with_no_model_call():
    from coa_serve.clients.sources_registry import SourceComposition

    env = _build(
        verdict='{"tiers": ["structured"], "operation": "lookup"}', composition=SourceComposition.empty_composition()
    )
    resp = await env.orch.resolve(_request("How many claims were filed last year?"))
    assert resp.result.outcome_code == "NO_ANSWERING_SOURCE"
    env.agentic.resolve.assert_not_awaited()
    assert env.orch._router._classifier._llm.calls == 0


@pytest.mark.asyncio
async def test_a_router_error_is_recorded_as_such_in_the_trace():
    env = _build(verdict="not json at all")
    trace = TraceCollector()
    await env.orch.resolve(_request(), trace=trace)
    step = next(s for s in trace.steps if s.step == "routing.select")
    assert step.status == "error"
    assert step.detail["outcome"] == "router-error"
    assert step.detail["planType"] is None


def _record_faithfulness_per_answer(env) -> None:
    """Make every Tier 3 attempt record a graph validation step whose verdict names its answer."""

    async def validate(*, trace, synthesized_answer, **_kwargs) -> None:
        trace.record(
            StepId.SHACL_VALIDATE,
            "success",
            1,
            detail={
                "source": "tier3-graph",
                "answerFaithfulness": {"verdict": "consistent", "answer": synthesized_answer},
            },
        )

    env.orch._run_tier3_shacl_validation = validate


def _faithfulness_answers(resp) -> list[str | None]:
    out = []
    for s in resp.result.trace:
        if s.step != StepId.SHACL_VALIDATE:
            continue
        verdict = s.detail.get("answerFaithfulness") if isinstance(s.detail, dict) else None
        out.append(verdict["answer"] if verdict else None)
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("speculative", [True, False])
async def test_an_escalated_answer_keeps_only_the_returned_answer_s_faithfulness_verdict(speculative):
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        knowledge_result=_tier3_result(answer="not in the excerpts", passages=True, insufficient_context=True),
    )
    env.orch._speculative_deep_reasoning = speculative
    _record_faithfulness_per_answer(env)
    resp = await env.orch.resolve(_request("is the request approved?"))
    assert resp.result.synthesized_answer == "deep answer"
    # The replaced standard answer's step stays (its findings are real), without a verdict.
    assert _faithfulness_answers(resp) == [None, "deep answer"]


@pytest.mark.asyncio
async def test_a_kept_standard_answer_keeps_its_faithfulness_verdict():
    env = _build(
        verdict='{"tiers": ["knowledge"], "operation": "lookup"}',
        knowledge_result=_tier3_result(answer="the request is declined", passages=True),
    )
    _record_faithfulness_per_answer(env)
    resp = await env.orch.resolve(_request("is the request approved?"))
    assert _faithfulness_answers(resp) == ["the request is declined"]
