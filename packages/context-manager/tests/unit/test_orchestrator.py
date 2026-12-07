# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Orchestrator — tiered resolution pipeline."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from coa_common.constants import StructuredBackend
from coa_serve.clients.base import QueryResult
from coa_serve.exceptions import AccessDeniedError, NoResultError
from coa_serve.graph_context import encode_supporting_statements
from coa_serve.models import InvokeRequest, InvokeResponse
from coa_serve.orchestrator import Orchestrator, TierGating
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier2.sql_firewall import FirewallResult, SQLFirewall
from coa_serve.tier2.strategy import StrategyOption, StrategyResult, StructuredQueryTier
from coa_serve.tier3.agentic.context import AccumulatedContext
from coa_serve.tier3.agentic.retriever import AgenticRetriever
from coa_serve.tier3.knowledge_retriever import Tier3Result
from coa_serve.tier3.vector_retriever import ChunkResult
from coa_serve.trace import TraceCollector


def _asked_over_a_grant_denying_revenue(orch) -> bool:
    """Whether the governed-metric match was asked with a grant filter that leaves out demo:revenue."""
    args = orch._metric_resolver.match.await_args.args
    return len(args) == 3 and not args[2](SimpleNamespace(metric_id="demo:revenue", name="revenue"))


def _make_strategy_result(*, success=True, empty=False, confidence=0.85, ontop_assembly=True):
    """Build a StrategyResult mimicking Ontop VKG output."""
    if not success:
        return None
    rows = [] if empty else [{"id": "1"}]
    return StrategyResult(
        sql="SELECT id FROM claims",
        rows=rows,
        columns=["id"],
        confidence=confidence,
        strategy_name=StrategyOption.ONTOP if ontop_assembly else StrategyOption.NL_TO_SQL,
        trace_steps=[],
        ontop_assembly=ontop_assembly,
        sparql="SELECT ?x WHERE { ?x a :Claim }" if ontop_assembly else "",
        row_count=len(rows),
        truncated=False,
        retrieved_tables=[] if ontop_assembly else ["claims"],
        expanded_tables=[] if ontop_assembly else ["claims", "policies"],
        ontology_version="2026-09-12T08:15:00Z" if ontop_assembly else "",
    )


def _make_orchestrator(
    metric_found=False,
    tier2_success=True,
    tier2_empty=False,
    tier2_ontop_assembly=True,
    tier2_confidence=0.85,
    strategy_side_effect=None,
    sources_registry=None,
    tier2_skip_evaluator=None,
    return_parts=False,
    vector_client=None,
    oss_ontology_index=None,
    tier1_metric_timeout_s=35,
    fragment_matcher=None,
):
    """Build orchestrator with mocked strategy tier.

    Args:
        metric_found: If True, Tier 1 metric resolver finds a match.
        tier2_success: If True, strategy returns a StrategyResult; if False, returns None.
        tier2_empty: If True, strategy result has no rows.
        tier2_ontop_assembly: If True, uses ontop assembly path; if False, nl_to_sql path.
        tier2_confidence: Confidence score for the strategy result.
        strategy_side_effect: If set, strategy.resolve raises this exception.
    """
    metric_resolver = AsyncMock()
    metric_resolver.match.return_value = MetricMatch(found=metric_found)
    metric_resolver.list_all = MagicMock(return_value=[])  # synchronous, as MetricResolver.list_all is
    query_executor = AsyncMock()
    if metric_found:
        metric_resolver.match.return_value = MetricMatch(
            found=True,
            metric_name="revenue",
            sql_template="SELECT sum(amount) FROM orders",
            columns=["total"],
            data_source_id="ds-orders",
        )
        query_executor.execute.return_value = QueryResult(
            rows=[{"total": 42000}], columns=["total"], row_count=1, truncated=False
        )

    # Build a mock strategy
    if strategy_side_effect:
        strategy_resolve = AsyncMock(side_effect=strategy_side_effect)
    elif not tier2_success:
        strategy_resolve = AsyncMock(return_value=None)
    else:
        strategy_result = _make_strategy_result(
            success=True,
            empty=tier2_empty,
            confidence=tier2_confidence,
            ontop_assembly=tier2_ontop_assembly,
        )
        strategy_resolve = AsyncMock(return_value=strategy_result)

    mock_strategy = MagicMock()
    mock_strategy.name = StrategyOption.ONTOP
    mock_strategy.supported_backends = frozenset({StructuredBackend.SQL})
    mock_strategy.resolve = strategy_resolve
    structured_query_tier = StructuredQueryTier(strategies=[mock_strategy])

    knowledge_retriever = AsyncMock()
    knowledge_retriever.lexical_enabled = False
    knowledge_retriever.resolve.return_value = Tier3Result(
        synthesized_answer="Based on the available context, claims are insurance requests.",
        supporting_content=(
            {
                "chunkId": "c1",
                "text": "Claims are...",
                "sourceDocumentId": "d1",
                "sourceDocumentName": "glossary.md",
                "relevanceScore": 0.92,
            },
        ),
        graph_context=({"uri": "urn:Claim", "label": "Claim", "type": "owl:Class", "relationships": ()},),
        confidence=0.75,
        trace_steps=(
            {"step": "vector_search", "status": "success", "durationMs": 200},
            {"step": "graph_traverse", "status": "success", "durationMs": 150},
            {"step": "llm_synthesize", "status": "success", "durationMs": 3000},
        ),
    )

    orch = Orchestrator(
        metric_resolver=metric_resolver,
        knowledge_retriever=knowledge_retriever,
        structured_query_tier=structured_query_tier,
        query_executor=query_executor,
        sources_registry=sources_registry,
        tier2_skip_evaluator=tier2_skip_evaluator,
        vector_client=vector_client,
        oss_ontology_index=oss_ontology_index,
        tier1_metric_timeout_s=tier1_metric_timeout_s,
        fragment_matcher=fragment_matcher,
    )
    if return_parts:
        return orch, {
            "strategy_resolve": strategy_resolve,
            "knowledge_retriever": knowledge_retriever,
            "metric_resolver": metric_resolver,
        }
    return orch


# A schema-visible caller (data-steward on "demo"): opting in to debug artifacts
# returns them only when the caller holds viewSource/viewOntology, and a caller
# with no roles never does (not even under the no-roles query bypass).
_STEWARD_PROFILE = {"userId": "steward-1", "resourceRoles": [{"role": "data-steward", "resourceUID": "demo"}]}


def _find_step(trace, step_name):
    return next((s for s in trace if s.step == step_name), None)


# ── Tier 2: Strategy Result Conversion ──────────────────────────────────


@pytest.mark.unit
class TestOrchestratorTier2:
    @pytest.mark.asyncio
    async def test_tier2_success_ontop_assembly(self):
        """Ontop strategy result is correctly assembled with sparql and sql."""
        orch = _make_orchestrator(tier2_success=True, tier2_ontop_assembly=True)
        # includeDebugInfo=True: opt in so the assembler surfaces query_used
        # / sparql_generated (default False withholds them for security).
        request = InvokeRequest(
            query="Show all claims",
            namespace="demo",
            profile=_STEWARD_PROFILE,
            options={"tierOverride": 2, "includeDebugInfo": True},
        )
        response = await orch.resolve(request)

        assert isinstance(response, InvokeResponse)
        assert response.result.tier == 2
        assert response.result.confidence.score == 0.85
        assert response.result.result_rows == [{"id": "1"}]
        assert response.result.sparql_generated == "SELECT ?x WHERE { ?x a :Claim }"
        assert response.result.query_used == "SELECT id FROM claims"
        # A successful query response names the ontology version it ran
        # against instead of discarding the value the VKG reported (#986).
        assert response.result.ontology_version == "2026-09-12T08:15:00Z"

    @pytest.mark.asyncio
    async def test_tier2_ontop_without_a_version_reports_null_not_empty(self):
        """An empty StrategyResult version assembles as None, not an empty string."""
        orch = _make_orchestrator(tier2_success=True, tier2_ontop_assembly=True)
        request = InvokeRequest(query="Show all claims", namespace="demo", options={"tierOverride": 2})
        orch._structured_query_tier._strategies[0].resolve.return_value.ontology_version = ""
        response = await orch.resolve(request)

        assert response.result.ontology_version is None

    @pytest.mark.asyncio
    async def test_tier2_success_nl_to_sql_assembly(self):
        """NL-to-SQL strategy result uses the nl_to_sql assembler path."""
        orch = _make_orchestrator(tier2_success=True, tier2_ontop_assembly=False)
        request = InvokeRequest(query="How many orders?", namespace="demo", options={"tierOverride": 2})
        response = await orch.resolve(request)

        assert isinstance(response, InvokeResponse)
        assert response.result.tier == 2
        assert response.result.confidence.score == 0.85
        assert response.result.result_rows == [{"id": "1"}]

    @pytest.mark.asyncio
    async def test_tier2_failure_falls_to_tier3(self):
        """When all strategies return None, orchestrator falls through to Tier 3."""
        orch = _make_orchestrator(tier2_success=False)
        request = InvokeRequest(query="Why did processing spike?", namespace="demo")
        response = await orch.resolve(request)

        assert response.result.tier == 3
        assert response.result.synthesized_answer is not None
        assert response.result.confidence.score == 0.75

    @pytest.mark.asyncio
    async def test_tier2_low_confidence_nonempty_falls_to_tier3(self):
        """A Tier-2 result that returned ROWS but with confidence below the floor
        is not a usable structured answer (e.g. a knowledge question forced through
        NL→SQL/VKG) — the orchestrator drops it and falls through to Tier 3."""
        orch = _make_orchestrator(tier2_success=True, tier2_empty=False, tier2_confidence=0.05)
        request = InvokeRequest(query="What does the handbook recommend?", namespace="demo")
        response = await orch.resolve(request)

        assert response.result.tier == 3
        assert response.result.synthesized_answer is not None

    @pytest.mark.asyncio
    async def test_tier2_pinned_keeps_low_confidence_result(self):
        """tierOverride=2 is an explicit request for structured — a low-confidence
        (non-empty) result is still returned, NOT dropped to Tier 3."""
        orch = _make_orchestrator(tier2_success=True, tier2_empty=False, tier2_confidence=0.05)
        request = InvokeRequest(query="Show claims", namespace="demo", options={"tierOverride": 2})
        response = await orch.resolve(request)

        assert response.result.tier == 2

    @pytest.mark.asyncio
    async def test_tier2_high_confidence_still_accepted(self):
        """Regression guard: a confident Tier-2 result (>= floor) is returned as
        Tier 2, not demoted."""
        orch = _make_orchestrator(tier2_success=True, tier2_empty=False, tier2_confidence=0.85)
        request = InvokeRequest(query="claims grouped by catastrophe", namespace="demo")
        response = await orch.resolve(request)

        assert response.result.tier == 2

    @pytest.mark.asyncio
    async def test_tier2_pinned_miss_raises_no_result(self):
        """/ Req 2: tierOverride=2 with a strategy miss raises a typed
        NoResultError (404 'no data found'), NOT a bare ValueError that the WS
        handler would surface as InternalError 500."""
        orch = _make_orchestrator(tier2_success=False)
        request = InvokeRequest(query="Show claims", namespace="demo", options={"tierOverride": 2})
        with pytest.raises(NoResultError) as exc_info:
            await orch.resolve(request)
        assert exc_info.value.status_code == 404
        assert exc_info.value.tier == 2

    @pytest.mark.asyncio
    async def test_tier2_empty_result_calibrated_confidence(self):
        """Empty rows from strategy result in calibrated (lowered) confidence."""
        orch = _make_orchestrator(tier2_success=True, tier2_empty=True)
        request = InvokeRequest(query="Show all claims", namespace="demo", options={"tierOverride": 2})
        response = await orch.resolve(request)

        assert response.result.tier == 2
        # 0.85 is the LLM self-rating in the mock; empty result must lower it
        assert response.result.confidence.score < 0.85
        assert "empty result" in response.result.confidence.rationale.lower()

    @pytest.mark.asyncio
    async def test_tier2_empty_result_still_accepted_without_pin(self):
        """Empty T2 result is still a valid answer (DB confirmed the query)."""
        orch = _make_orchestrator(tier2_success=True, tier2_empty=True)
        response = await orch.resolve(InvokeRequest(query="Show all claims", namespace="demo"))
        assert response.result.tier == 2
        assert response.result.confidence.score < 0.85

    @pytest.mark.asyncio
    async def test_tier2_low_confidence_still_returns_if_db_succeeded(self):
        """Tier 2 with low confidence but rows present still returns Tier 2."""
        orch = _make_orchestrator(tier2_success=True, tier2_confidence=0.4)
        request = InvokeRequest(query="Complex aggregation query", namespace="demo")
        response = await orch.resolve(request)

        assert response.result.tier == 2
        assert response.result.confidence.score == 0.4
        assert response.result.result_rows == [{"id": "1"}]


@pytest.mark.unit
class TestOntologyVersionTruthfulness:
    """Only the path with an in-band snapshot version (Ontop) names one; every
    other path reports null BY DESIGN — a namespace-level "current version"
    is not the version a given query used (#986)."""

    @pytest.mark.asyncio
    async def test_tier1_metric_answer_is_null(self):
        orch = _make_orchestrator(metric_found=True)
        response = await orch.resolve(InvokeRequest(query="What is revenue?", namespace="demo"))

        assert response.result.tier == 1
        assert response.result.ontology_version is None

    @pytest.mark.asyncio
    async def test_nl_to_sql_answer_is_null(self):
        orch = _make_orchestrator(tier2_success=True, tier2_ontop_assembly=False)
        request = InvokeRequest(query="How many orders?", namespace="demo", options={"tierOverride": 2})
        response = await orch.resolve(request)

        assert response.result.tier == 2
        assert response.result.ontology_version is None

    @pytest.mark.asyncio
    async def test_tier3_answer_is_null(self):
        orch = _make_orchestrator(tier2_success=False)
        response = await orch.resolve(InvokeRequest(query="Why did processing spike?", namespace="demo"))

        assert response.result.tier == 3
        assert response.result.ontology_version is None

    @pytest.mark.asyncio
    async def test_deep_reasoning_answer_is_null(self):
        orch = _make_orchestrator()
        orch._agentic_retriever = AsyncMock()
        orch._agentic_retriever.resolve.return_value = Tier3Result(
            synthesized_answer="Combined structured and document evidence answer.",
            supporting_content=(),
            graph_context=(),
            confidence=0.7,
            trace_steps=(),
        )
        request = InvokeRequest(query="q", namespace="demo", options={"mode": "deep-reasoning"})
        response = await orch.resolve(request)

        assert response.result.metadata["mode"] == "deep-reasoning"
        assert response.result.ontology_version is None
        # #1166 cut #2: mode is ALSO surfaced structurally (not only in free-form
        # metadata) so the console labels by mode instead of mis-reading tier=3.
        assert response.result.execution_mode == "deep-reasoning"

    @pytest.mark.asyncio
    async def test_deep_reasoning_query_artifacts_gated_by_debug_info(self):
        """#1166 cut #3: Deep Reasoning returns the SQL/SPARQL its agentic loop ran
        — but only when the caller opts in via options.includeDebugInfo (same gate
        as Standard mode). Default request withholds them (info-disclosure)."""

        def _make_dr_orch():
            orch = _make_orchestrator()
            orch._agentic_retriever = AsyncMock()
            orch._agentic_retriever.resolve.return_value = Tier3Result(
                synthesized_answer="Answer from executed queries.",
                supporting_content=(),
                graph_context=(),
                confidence=0.7,
                trace_steps=(),
                query_used="SELECT revenue FROM t",
                sparql_generated="SELECT ?r WHERE { ?x :revenue ?r }",
            )
            return orch

        # Opted in → artifacts surfaced.
        on = await _make_dr_orch().resolve(
            InvokeRequest(
                query="q",
                namespace="demo",
                profile=_STEWARD_PROFILE,
                options={"mode": "deep-reasoning", "includeDebugInfo": True},
            )
        )
        assert on.result.query_used == "SELECT revenue FROM t"
        assert on.result.sparql_generated == "SELECT ?r WHERE { ?x :revenue ?r }"

        # Default (no includeDebugInfo) → withheld.
        off = await _make_dr_orch().resolve(
            InvokeRequest(query="q", namespace="demo", options={"mode": "deep-reasoning"})
        )
        assert off.result.query_used is None
        assert off.result.sparql_generated is None


# ── Tier 1: Metric Resolution ───────────────────────────────────────────


@pytest.mark.unit
class TestOrchestratorTier1:
    @pytest.mark.asyncio
    async def test_tier1_pinned_miss_raises_no_result(self):
        """tierOverride=1 with no metric match is a 'no data found'
        outcome — raises NoResultError (404), not a bare ValueError → InternalError
        500. This is the exact path that 500'd when 0 metrics were loaded due to
        the legacy graph-URI bug."""
        orch = _make_orchestrator(metric_found=False)
        request = InvokeRequest(query="unmatched query", namespace="demo", options={"tierOverride": 1})
        with pytest.raises(NoResultError) as exc_info:
            await orch.resolve(request)
        assert exc_info.value.status_code == 404
        assert exc_info.value.tier == 1

    @pytest.mark.asyncio
    async def test_tier1_match_returns_deterministic(self):
        orch = _make_orchestrator(metric_found=True)
        # includeDebugInfo=True: opt in so the assembler surfaces query_used
        # (default False withholds it for security).
        request = InvokeRequest(
            query="What is revenue?",
            namespace="demo",
            profile=_STEWARD_PROFILE,
            options={"includeDebugInfo": True},
        )
        response = await orch.resolve(request)

        assert response.result.tier == 1
        assert response.result.confidence.score == 1.0
        assert response.result.result_rows == [{"total": 42000}]
        assert response.result.query_used == "SELECT sum(amount) FROM orders"
        assert orch._query_executor.execute.call_args.kwargs["timeout_seconds"] == 35

    @pytest.mark.asyncio
    async def test_tier1_configured_timeout_is_forwarded(self):
        orch = _make_orchestrator(metric_found=True, tier1_metric_timeout_s=75)
        await orch.resolve(InvokeRequest(query="What is revenue?", namespace="demo"))

        assert orch._query_executor.execute.call_args.kwargs["timeout_seconds"] == 75

    @pytest.mark.asyncio
    async def test_tier1_timeout_is_clamped_to_request_deadline(self):
        deadline = MagicMock()
        deadline.remaining_s.return_value = 7.9
        orch = _make_orchestrator(metric_found=True, tier1_metric_timeout_s=75)
        await orch.resolve(
            InvokeRequest(query="What is revenue?", namespace="demo"),
            deadline=deadline,
        )

        assert orch._query_executor.execute.call_args.kwargs["timeout_seconds"] == 7

    @pytest.mark.asyncio
    async def test_tier1_skips_execution_when_request_deadline_is_exhausted(self):
        deadline = MagicMock()
        deadline.remaining_s.return_value = 0.9
        orch = _make_orchestrator(metric_found=True)
        response = await orch.resolve(
            InvokeRequest(query="What is revenue?", namespace="demo"),
            deadline=deadline,
        )

        assert response.result.tier == 2
        orch._query_executor.execute.assert_not_awaited()
        deadline.remaining_s.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_multi_metric_bypasses_tier1(self):
        """DoD: a query matching >1 metric must NOT run Tier-1 (the first
        metric) — it bypasses to Tier-2/3. Regression for the codex-found bug."""
        orch = _make_orchestrator(metric_found=True)
        # Resolver reports an ambiguous multi-metric match.
        orch._metric_resolver.match.return_value = MetricMatch(
            found=True,
            metric_name="revenue",
            sql_template="SELECT sum(amount) FROM orders",
            match_count=2,
        )
        request = InvokeRequest(query="compare revenue and cost", namespace="demo")
        response = await orch.resolve(request)

        # Must NOT be a Tier-1 answer, and the metric executor must not have run.
        assert response.result.tier != 1
        orch._query_executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_allowed_metrics_blocks_unauthorized_metric(self):
        """allowedMetrics grant restriction denies execution of metrics not in the list.

        The match is asked over the grant, so a real resolver never returns revenue; this mock returns it anyway, and
        the grant check after the match (the backstop) still denies it."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = MetricMatch(
            found=True,
            metric_id="demo:revenue",
            metric_name="revenue",
            sql_template="SELECT sum(amount) FROM orders",
            columns=["total"],
            data_source_id="ds-orders",
        )
        request = InvokeRequest(
            query="What is revenue?",
            namespace="demo",
            profile={
                "userId": "alice@example.com",
                "allowedMetrics": ["demo:cost", "demo:profit"],  # revenue not in list
            },
        )

        with pytest.raises(AccessDeniedError) as exc_info:
            await orch.resolve(request)

        # Check the reason attribute (message is always "Access denied")
        assert exc_info.value.reason == "Access denied"
        assert _asked_over_a_grant_denying_revenue(orch)
        # Executor must not have been called
        orch._query_executor.execute.assert_not_awaited()

    @pytest.mark.parametrize(
        ("allowed_metrics", "case_allowed_metrics"),
        [
            # allowedMetrics match by metric_id allows execution.
            pytest.param("demo:revenue", "demo:cost", id="allowed_metrics_allows_metric_by_id"),
            # allowedMetrics match by metric_name allows execution.
            pytest.param("revenue", "cost", id="allowed_metrics_allows_metric_by_name"),
        ],
    )
    @pytest.mark.asyncio
    async def test_allowed_metrics_allows_metric_by(self, allowed_metrics, case_allowed_metrics):
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = MetricMatch(
            found=True,
            metric_id="demo:revenue",
            metric_name="revenue",
            sql_template="SELECT sum(amount) FROM orders",
            columns=["total"],
            data_source_id="ds-orders",
        )
        request = InvokeRequest(
            query="What is revenue?",
            namespace="demo",
            profile={
                "userId": "alice@example.com",
                "allowedMetrics": [allowed_metrics, case_allowed_metrics],
            },
        )

        response = await orch.resolve(request)

        assert response.result.tier == 1
        orch._query_executor.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_empty_allowed_metrics_denies_all(self):
        """SEMANTICS CHANGE — a declared-empty allowedMetrics is a deny-all restriction.

        This previously asserted the opposite (empty = unrestricted), which was the
        same empty-vs-absent collapse that made an empty tableAllowlist fail open in
        the SQL firewall. A grant declaring ``allowedMetrics: []`` means "no metrics
        permitted"; absence of the key still means unrestricted — see the test below. The match is asked over the
        grant; this mock returns revenue anyway, and the backstop denies it.
        """
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = MetricMatch(
            found=True,
            metric_id="demo:revenue",
            metric_name="revenue",
            sql_template="SELECT sum(amount) FROM orders",
            columns=["total"],
            data_source_id="ds-orders",
        )
        request = InvokeRequest(
            query="What is revenue?",
            namespace="demo",
            profile={
                "userId": "alice@example.com",
                "allowedMetrics": [],  # declared empty = no metrics permitted
            },
        )

        with pytest.raises(AccessDeniedError) as exc_info:
            await orch.resolve(request)

        assert exc_info.value.reason == "Access denied"
        assert _asked_over_a_grant_denying_revenue(orch)
        orch._query_executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unset_allowed_metrics_permits_all(self):
        """Unset allowedMetrics = no restriction (sparse opt-in convention)."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = MetricMatch(
            found=True,
            metric_id="demo:revenue",
            metric_name="revenue",
            sql_template="SELECT sum(amount) FROM orders",
            columns=["total"],
            data_source_id="ds-orders",
        )
        request = InvokeRequest(
            query="What is revenue?",
            namespace="demo",
            profile={"userId": "alice@example.com"},  # no allowedMetrics key
        )

        response = await orch.resolve(request)

        assert response.result.tier == 1
        orch._query_executor.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_contract_shape_dimensions_round_trip(self):
        """Round-trip the CONTRACT's dimensions shape (a list of DimensionFilter)
        through the orchestrator, not a hand-built dict — the gap that let issue
        #53 through. Uses the REAL substitute_dimensions so the bound SQL is
        asserted end to end."""

        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = MetricMatch(
            found=True,
            metric_name="revenue",
            sql_template="SELECT sum(amount) FROM orders WHERE region = :region",
            columns=["total"],
            data_source_id="ds-orders",
            dimensions=["region"],
            match_count=1,
            match_confidence=1.0,
        )
        request = InvokeRequest(
            query="What is revenue?",
            namespace="demo",
            profile=_STEWARD_PROFILE,
            options={
                "dimensions": [{"name": "region", "value": "EMEA", "operator": "="}],
                # opt in so query_used is present for the round-trip assert
                # (the flag is gated off by default for security).
                "includeDebugInfo": True,
            },
        )

        response = await orch.resolve(request)

        assert response.result.tier == 1
        # The caller's value is bound as a quoted SQL literal, not interpolated.
        assert response.result.query_used == "SELECT sum(amount) FROM orders WHERE region = 'EMEA'"

    @pytest.mark.asyncio
    async def test_contract_shape_dimensions_no_placeholder_template(self):
        """A filter the matched metric's SQL cannot apply falls through to a
        richer tier rather than answering the WRONG question.

        Two things are asserted at once. The shape no longer 500s (issue #53 —
        ``.items()`` ran before placeholder matching, so every Tier-1 metric
        raised AttributeError, not just parameterized ones). And the fix does not
        trade that 500 for a silent wrong answer: the unfiltered GLOBAL total
        must NOT be returned at Tier-1's confidence 1.0 just because the template
        has nowhere to bind ``region``.
        """

        orch = _make_orchestrator(metric_found=True)
        request = InvokeRequest(
            query="What is revenue?",
            namespace="demo",
            options={"dimensions": [{"name": "region", "value": "EMEA"}]},
        )

        response = await orch.resolve(request)

        assert response.result.tier == 2
        # The unfiltered template must never be executed.
        assert response.result.query_used != "SELECT sum(amount) FROM orders"
        orch._query_executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT sum(amount) FROM orders -- :region",
            "SELECT sum(amount) FROM orders /* {region} */",
        ],
    )
    async def test_comment_only_dimension_never_executes_tier1(self, sql):
        """A comment cannot satisfy the caller's requested region filter."""
        from coa_serve.tier1.metric_resolver import MetricResolver, declared_dimensions

        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.substitute_dimensions = MetricResolver.substitute_dimensions
        orch._metric_resolver.match.return_value = MetricMatch(
            found=True,
            metric_name="revenue",
            sql_template=sql,
            data_source_id="ds-orders",
            dimensions=declared_dimensions(sql),
        )
        request = InvokeRequest(
            query="What is revenue?",
            namespace="demo",
            options={"dimensions": [{"name": "region", "value": "EMEA"}]},
        )

        response = await orch.resolve(request)

        assert response.result.tier == 2
        orch._query_executor.execute.assert_not_awaited()
        assert any(
            step.step == "t1.metric_match" and step.status == "dimension_substitution_failed"
            for step in response.result.trace
        )

    @pytest.mark.asyncio
    async def test_malformed_dimensions_falls_through_not_500(self):
        """Defense in depth: a non-mapping reaching Tier-1 from an unvalidated
        internal caller fails CLOSED to Tier-2/3 instead of raising
        AttributeError → blanket 500."""

        orch = _make_orchestrator(metric_found=True)
        request = InvokeRequest(query="What is revenue?", namespace="demo")
        # Bypass model normalization the way an internal caller would.
        request.options["dimensions"] = [{"name": "region", "value": "EMEA"}]

        response = await orch.resolve(request)

        assert response.result.tier == 2
        orch._query_executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_executor_error_raises_data_source_unavailable(self):
        """executor failure (e.g. table not found) must not crash with
        generic 500. Raises DataSourceUnavailableError (502) with trace."""
        from coa_serve.exceptions import DataSourceUnavailableError

        orch = _make_orchestrator(metric_found=True)
        orch._query_executor.execute.side_effect = RuntimeError('relation "orders" does not exist')

        request = InvokeRequest(query="What is revenue?", namespace="demo")
        with structlog.testing.capture_logs() as logs, pytest.raises(DataSourceUnavailableError) as exc_info:
            await orch.resolve(request)
        assert "revenue" in exc_info.value.message
        assert exc_info.value.status_code == 502
        failure = next(log for log in logs if log["event"] == "tier1_execute_failed")
        assert failure["timeout_seconds"] == 35

    @pytest.mark.asyncio
    async def test_executor_returning_nothing_raises_data_source_unavailable(self):
        from coa_serve.exceptions import DataSourceUnavailableError

        orch = _make_orchestrator(metric_found=True)
        orch._query_executor.execute.return_value = None
        with pytest.raises(DataSourceUnavailableError, match="TypeError"):
            await orch.resolve(InvokeRequest(query="What is revenue?", namespace="demo"))

    @pytest.mark.asyncio
    async def test_cross_namespace_sql_reference_raises_access_denied(self):
        """A Tier-1 executor error caused by the namespace-scope firewall surfaces
        as NamespaceScopeDeniedError (403) with its policy reason — not a masked
        500/502 — while generic executor errors stay DataSourceUnavailableError."""
        from coa_serve.exceptions import NamespaceScopeDeniedError
        from coa_serve.tier2.sql_firewall import NamespaceSQLScopeError

        orch = _make_orchestrator(metric_found=True)
        cause = NamespaceSQLScopeError("database 'other' not available in the requested namespace")
        err = RuntimeError("Access denied: SQL reference is outside the requested namespace")
        err.__cause__ = cause
        orch._query_executor.execute.side_effect = err

        request = InvokeRequest(query="What is revenue?", namespace="demo")
        with pytest.raises(NamespaceScopeDeniedError) as exc_info:
            await orch.resolve(request)
        assert exc_info.value.status_code == 403
        assert "outside the requested namespace" in exc_info.value.message

    @pytest.mark.asyncio
    async def test_firewall_error_falls_through_to_tier3(self):
        """firewall rejection (e.g. legacy expression fragment) must not
        crash with 500. Falls through to Tier 2/3."""
        from coa_serve.tier2.sql_firewall import UnsafeSQLError

        orch = _make_orchestrator(metric_found=True)
        orch._firewall = MagicMock()
        orch._firewall.evaluate.side_effect = UnsafeSQLError("Only SELECT statements are allowed, got: Sum")

        request = InvokeRequest(query="What is revenue?", namespace="demo")
        response = await orch.resolve(request)

        # Falls through (no 500 crash); lands on next available tier
        assert response.result.tier != 1


# ── Tier 1: Residual-Qualifier Gate ─────────────────────────────────────


def _qualified_match(residual: str, **overrides) -> MetricMatch:
    """A Tier-1 hit whose question carried ``residual`` words the metric can't express."""
    fields = {
        "found": True,
        "metric_id": "demo:revenue",
        "metric_name": "revenue",
        "sql_template": "SELECT sum(amount) FROM orders",
        "columns": ["total"],
        "data_source_id": "ds-orders",
        "matched_text": "revenue",
        "residual": residual,
    }
    fields.update(overrides)
    return MetricMatch(**fields)


@pytest.mark.unit
class TestTier1ResidualQualifierGate:
    """A metric match that leaves part of the question unconsumed is a PARTIAL
    match. Tier-1 runs the metric's SQL verbatim and parses no filter/grouping/time
    window out of the NL, so answering would return the unfiltered aggregate at
    confidence 1.0 with nothing marking the drop. It must decline to Tier 2 instead.
    """

    @pytest.mark.asyncio
    async def test_residual_qualifier_bypasses_tier1(self):
        """ "What was total revenue for the Gold loyalty tier?" — the Gold filter is
        unexpressible, so Tier-1 declines and the metric SQL never runs."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = _qualified_match("gold loyalty tier")
        request = InvokeRequest(
            query="What was total revenue for the Gold loyalty tier?",
            namespace="demo",
        )

        response = await orch.resolve(request)

        assert response.result.tier != 1
        orch._query_executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_bypass_records_unhandled_qualifier_in_trace(self):
        """The dropped span is named in the trace — the evidence previously missing."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = _qualified_match("last quarter")
        request = InvokeRequest(query="What is revenue last quarter?", namespace="demo")

        response = await orch.resolve(request)

        step = _find_step(response.result.trace, "t1.metric_match")
        assert step is not None
        assert step.status == "residual_qualifier_bypass"
        assert step.detail["unhandledQualifier"] == "last quarter"
        assert step.detail["metricName"] == "revenue"
        # Paired with the span that DID match, so a surprising bypass is diagnosable
        # from the trace alone.
        assert step.detail["matchedText"] == "revenue"

    @pytest.mark.asyncio
    async def test_bypass_records_no_tier1_success_step(self):
        """A declined question must not also record a Tier-1 hit — the gate is
        checked before the success trace, so there is exactly one metric_match step."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = _qualified_match("gold loyalty tier")
        request = InvokeRequest(query="revenue for the Gold loyalty tier", namespace="demo")

        response = await orch.resolve(request)

        matches = [s for s in response.result.trace if s.step == "t1.metric_match"]
        assert len(matches) == 1
        assert matches[0].status != "success"

    @pytest.mark.asyncio
    async def test_no_residual_still_answers_from_tier1(self):
        """Regression guard: a fully-consumed question is unaffected by the gate."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = _qualified_match("")
        request = InvokeRequest(query="What is revenue?", namespace="demo")

        response = await orch.resolve(request)

        assert response.result.tier == 1
        assert response.result.confidence.score == 1.0
        orch._query_executor.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_caller_supplied_dimensions_exempt_from_gate(self):
        """``options.dimensions`` is the documented out-of-band filter channel, so a
        request carrying them has already expressed its qualifier — the residual
        words are that same intent restated in prose. Tier-1 still answers."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = _qualified_match(
            "north region", dimensions=["region"], sql_template="SELECT sum(amount) FROM orders WHERE region = :region"
        )
        request = InvokeRequest(
            query="revenue for the north region",
            namespace="demo",
            options={"dimensions": {"region": "north"}},
        )

        response = await orch.resolve(request)

        assert response.result.tier == 1
        orch._query_executor.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_tier1_pin_exempt_from_gate(self):
        """``tierOverride=1`` is an explicit instruction to answer from the metric
        path; bypassing would turn the pin into a 404. Only the AUTOMATIC path
        re-routes."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = _qualified_match("gold loyalty tier")
        request = InvokeRequest(
            query="revenue for the Gold loyalty tier",
            namespace="demo",
            options={"tierOverride": 1},
        )

        response = await orch.resolve(request)

        assert response.result.tier == 1
        orch._query_executor.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_multi_metric_bypass_takes_precedence(self):
        """Ambiguity is reported as the multi-metric bypass even when a residual is
        also present — that check runs first and is the more specific reason."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = _qualified_match("compare last year", match_count=2)
        request = InvokeRequest(query="compare revenue and cost last year", namespace="demo")

        response = await orch.resolve(request)

        step = _find_step(response.result.trace, "t1.metric_match")
        assert step is not None
        assert step.status == "multi_metric_bypass"
        orch._query_executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_residual_on_a_miss_is_not_a_bypass(self):
        """No match at all is still recorded as a miss, not a residual bypass — the
        gate only applies to a found metric."""
        orch = _make_orchestrator(metric_found=False)
        orch._metric_resolver.match.return_value = MetricMatch(found=False, residual="gold loyalty tier")
        request = InvokeRequest(query="who are our Gold loyalty tier customers?", namespace="demo")

        response = await orch.resolve(request)

        step = _find_step(response.result.trace, "t1.metric_match")
        assert step is not None
        assert step.status == "miss"

    @pytest.mark.asyncio
    async def test_declined_metric_formula_reaches_tier2(self):
        """The gate is right to decline, but declining must not be TOTAL: if the
        authored formula is dropped, Tier 2 reinvents the metric. The governed SQL
        must arrive in the Tier-2 context."""
        orch, parts = _make_orchestrator(metric_found=True, return_parts=True)
        orch._metric_resolver.match.return_value = _qualified_match(
            "using the operational recency-based definition",
            metric_name="active_customer",
            sql_template="SELECT count(*) FROM customers WHERE last_seen > now() - interval '90 days'",
            description="Customers active by operational recency.",
            dimensions=["region"],
        )
        request = InvokeRequest(
            query="How many active customers do we have (using the operational recency-based definition)?",
            namespace="demo",
        )

        await orch.resolve(request)

        context = parts["strategy_resolve"].await_args.args[2]
        assert context.declined_metric is not None, "Tier 2 received no governed definition"
        assert context.declined_metric.metric_name == "active_customer"
        assert "interval '90 days'" in context.declined_metric.sql_template
        assert context.declined_metric.unhandled_qualifier == "using the operational recency-based definition"
        assert context.declined_metric.description == "Customers active by operational recency."
        assert context.declined_metric.dimensions == ("region",)

    @pytest.mark.asyncio
    async def test_namespace_name_residual_forwards_the_governed_definition(self):
        """The tenant's own name survives as residual and trips the gate. We
        deliberately do NOT strip it — the gate has no schema and cannot tell a filter
        from a dataset name. Instead Tier 2 gets the governed formula plus the
        unhandled token and decides, so the answer stops diverging from the governed
        definition by way of a reinvented query."""
        orch, parts = _make_orchestrator(metric_found=True, return_parts=True)
        orch._metric_resolver.match.return_value = _qualified_match(
            "anycompany",
            metric_name="open_claim_count",
            sql_template="SELECT count(*) FROM claims WHERE claim_status_code = 'OPEN'",
        )
        request = InvokeRequest(query="How many open claims does AnyCompany have?", namespace="demo")

        response = await orch.resolve(request)

        # The gate still fires — unchanged, deliberate.
        step = _find_step(response.result.trace, "t1.metric_match")
        assert step is not None
        assert step.status == "residual_qualifier_bypass"
        assert step.detail["unhandledQualifier"] == "anycompany"
        # …but the governed definition is no longer lost.
        context = parts["strategy_resolve"].await_args.args[2]
        assert context.declined_metric is not None
        assert "claim_status_code = 'OPEN'" in context.declined_metric.sql_template
        assert context.declined_metric.unhandled_qualifier == "anycompany"

    @pytest.mark.asyncio
    async def test_trace_reports_the_definition_was_forwarded(self):
        """ "Did Tier 2 actually get the definition?" must be answerable from the
        trace alone, not by reading Tier-2's prompt."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = _qualified_match("last quarter")

        response = await orch.resolve(InvokeRequest(query="What is revenue last quarter?", namespace="demo"))

        step = _find_step(response.result.trace, "t1.metric_match")
        assert step is not None
        assert step.detail["governedDefinitionForwarded"] is True

    @pytest.mark.asyncio
    async def test_metric_without_a_template_reports_nothing_forwarded(self):
        """A metric authored with no SQL has no formula to forward; the trace must
        say so rather than claiming a definition reached Tier 2."""
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = _qualified_match("last quarter", sql_template="")

        response = await orch.resolve(InvokeRequest(query="What is revenue last quarter?", namespace="demo"))

        step = _find_step(response.result.trace, "t1.metric_match")
        assert step is not None
        assert step.detail["governedDefinitionForwarded"] is False

    @pytest.mark.asyncio
    async def test_tier1_miss_forwards_no_governed_definition(self):
        """Only a DECLINED match carries a definition forward. A plain miss must not,
        or Tier 2 would be handed a formula for a metric the question never named."""
        orch, parts = _make_orchestrator(metric_found=False, return_parts=True)
        orch._metric_resolver.match.return_value = MetricMatch(found=False)

        await orch.resolve(InvokeRequest(query="who are our customers?", namespace="demo"))

        context = parts["strategy_resolve"].await_args.args[2]
        assert context.declined_metric is None

    @pytest.mark.asyncio
    async def test_multi_metric_bypass_forwards_no_governed_definition(self):
        """An ambiguous multi-metric question has no single authored definition to
        forward — picking the first would be arbitrary."""
        orch, parts = _make_orchestrator(metric_found=True, return_parts=True)
        orch._metric_resolver.match.return_value = _qualified_match("compare last year", match_count=2)

        await orch.resolve(InvokeRequest(query="compare revenue and cost last year", namespace="demo"))

        context = parts["strategy_resolve"].await_args.args[2]
        assert context.declined_metric is None

    @pytest.mark.asyncio
    async def test_declined_unauthorized_metric_is_denied_not_forwarded(self):
        """SECURITY REGRESSION (#1116 review): the residual-decline path must run the
        allowedMetrics grant check too. A principal denied a metric could otherwise
        append a qualifier, trip the gate, and have the forbidden metric's formula +
        description forwarded into the Tier-2 prompt — using a metric they may not
        access. The decline must instead raise AccessDeniedError, exactly as the
        clean-question path does, and Tier 2 must never be reached. The match is asked over the grant, so a real
        resolver never returns revenue; this mock returns it anyway, and the backstop denies it."""
        orch, parts = _make_orchestrator(metric_found=True, return_parts=True)
        orch._metric_resolver.match.return_value = _qualified_match(
            "for the gold tier",
            metric_name="revenue",
            metric_id="demo:revenue",
            sql_template="SELECT sum(amount) FROM orders",
        )
        request = InvokeRequest(
            query="What was revenue for the gold tier?",
            namespace="demo",
            profile={
                "userId": "alice@example.com",
                "allowedMetrics": ["demo:cost"],  # revenue NOT permitted
            },
        )

        with pytest.raises(AccessDeniedError) as exc_info:
            await orch.resolve(request)

        assert exc_info.value.reason == "Access denied"
        assert _asked_over_a_grant_denying_revenue(orch)
        # The forbidden definition must NOT have reached Tier 2.
        parts["strategy_resolve"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_declined_authorized_metric_still_forwards(self):
        """Control for the security test: when the metric IS permitted, the declined
        definition is still forwarded — the grant check hoist must not break the
        happy path."""
        orch, parts = _make_orchestrator(metric_found=True, return_parts=True)
        orch._metric_resolver.match.return_value = _qualified_match(
            "for the gold tier", metric_name="revenue", metric_id="demo:revenue"
        )
        request = InvokeRequest(
            query="What was revenue for the gold tier?",
            namespace="demo",
            profile={"userId": "alice@example.com", "allowedMetrics": ["demo:revenue"]},
        )

        await orch.resolve(request)

        context = parts["strategy_resolve"].await_args.args[2]
        assert context.declined_metric is not None
        assert context.declined_metric.metric_name == "revenue"


# ── Tier 3 Fallback ─────────────────────────────────────────────────────


@pytest.mark.unit
class TestOrchestratorTier3Fallback:
    @pytest.mark.asyncio
    async def test_strategy_failure_falls_to_tier3(self):
        orch = _make_orchestrator(tier2_success=False)
        request = InvokeRequest(query="Explain the data model", namespace="demo")
        response = await orch.resolve(request)

        assert response.result.tier == 3
        assert "claims are insurance" in response.result.synthesized_answer.lower()

    @pytest.mark.asyncio
    async def test_tier_override_skips_earlier_tiers(self):
        orch = _make_orchestrator(metric_found=True)
        request = InvokeRequest(query="test", namespace="demo", options={"tierOverride": 3})
        response = await orch.resolve(request)

        # tierOverride=3 skips tier1 and tier2, goes straight to tier3
        assert response.result.tier == 3

    @pytest.mark.parametrize(
        "tier_override",
        [
            pytest.param(5, id="invalid_tier_override_raises"),
            pytest.param(99, id="tier_override_99_raises"),
        ],
    )
    @pytest.mark.asyncio
    async def test_raises(self, tier_override):
        orch = _make_orchestrator()
        request = InvokeRequest(query="test", namespace="demo", options={"tierOverride": tier_override})
        with pytest.raises(ValueError, match="Invalid tierOverride"):
            await orch.resolve(request)

    @pytest.mark.asyncio
    async def test_tier2_failure_falls_to_tier3(self):
        """When strategy tier returns None, falls to Tier 3."""
        orch = _make_orchestrator(tier2_success=False)
        request = InvokeRequest(query="test", namespace="demo")
        response = await orch.resolve(request)
        assert response.result.tier == 3

    @pytest.mark.asyncio
    async def test_tier1_miss_passes_catalog_summary_to_tier3(self):
        """after a Tier-1 miss, list_all() catalog is passed to Tier 3
        so questions like 'list my metrics' get answered from the catalog."""
        orch, parts = _make_orchestrator(metric_found=False, tier2_success=False, return_parts=True)
        catalog = [{"name": "revenue", "description": "Total rev", "dimensions": ["month"]}]
        # list_all is a sync method, override the AsyncMock default
        parts["metric_resolver"].list_all = MagicMock(return_value=catalog)

        request = InvokeRequest(query="list my metrics", namespace="demo")
        await orch.resolve(request)

        parts["metric_resolver"].list_all.assert_called_once_with("demo")
        # Verify catalog_summary was forwarded to knowledge_retriever.resolve
        call_kwargs = parts["knowledge_retriever"].resolve.call_args.kwargs
        assert call_kwargs["catalog_summary"] == catalog


# ── includeSupporting option ─────────────────────────────────────────────


_INCLUDE_SUPPORTING_KEEPS = [{}, {"includeSupporting": True}, {"includeSupporting": None}]


def _serialized_result(response: InvokeResponse) -> dict:
    """The result dict exactly as the handler puts it on the wire (main.py / sse_emitter.py)."""
    return response.model_dump(by_alias=True, exclude_none=True, mode="json")["result"]


def _deep_reasoning_orchestrator() -> Orchestrator:
    orch = _make_orchestrator()
    orch._agentic_retriever = AsyncMock()
    orch._agentic_retriever.resolve.return_value = Tier3Result(
        synthesized_answer="Combined structured and document evidence answer.",
        supporting_content=({"chunkId": "a1", "text": "Evidence...", "relevanceScore": 0.8},),
        graph_context=(),
        confidence=0.7,
        trace_steps=(),
    )
    return orch


@pytest.mark.unit
class TestIncludeSupporting:
    """options.includeSupporting=False omits supportingContent from a Tier-3 response.

    Any other value (absent, True, None) keeps the chunks — the documented default.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("options", _INCLUDE_SUPPORTING_KEEPS)
    async def test_resolve_include_supporting_not_false_returns_chunks(self, options):
        orch = _make_orchestrator(tier2_success=False)
        response = await orch.resolve(InvokeRequest(query="Explain the data model", namespace="demo", options=options))

        assert [c["chunkId"] for c in _serialized_result(response)["supportingContent"]] == ["c1"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("options", _INCLUDE_SUPPORTING_KEEPS)
    async def test_resolve_deep_reasoning_include_supporting_not_false_returns_chunks(self, options):
        orch = _deep_reasoning_orchestrator()
        request = InvokeRequest(query="q", namespace="demo", options={"mode": "deep-reasoning", **options})
        response = await orch.resolve(request)

        assert [c["chunkId"] for c in _serialized_result(response)["supportingContent"]] == ["a1"]

    @pytest.mark.asyncio
    async def test_resolve_include_supporting_false_omits_field(self):
        orch = _make_orchestrator(tier2_success=False)
        request = InvokeRequest(query="Explain the data model", namespace="demo", options={"includeSupporting": False})
        response = await orch.resolve(request)

        result = _serialized_result(response)
        assert result["tier"] == 3
        assert "claims are insurance" in result["synthesizedAnswer"].lower()
        assert "supportingContent" not in result

    @pytest.mark.asyncio
    async def test_resolve_deep_reasoning_include_supporting_false_omits_field(self):
        orch = _deep_reasoning_orchestrator()
        request = InvokeRequest(
            query="q", namespace="demo", options={"mode": "deep-reasoning", "includeSupporting": False}
        )
        response = await orch.resolve(request)

        result = _serialized_result(response)
        assert result["metadata"]["mode"] == "deep-reasoning"
        assert "supportingContent" not in result


_CONTRACT_SOURCE_DOC = "aws:tenant:source:document-17"
_CONTRACT_CHUNK_TEXT = "Claims must be filed within 30 days of the incident."
_CONTRACT_LEGACY_LABEL = "Legacy display label"
_CONTRACT_GRAPH_STATEMENT = "A claim filed late is reviewed by the appeals board."
_CONTRACT_RELATIONSHIP = {
    "sourceUri": "urn:Claim",
    "predicateUri": "urn:coveredBy",
    "targetUri": "urn:Policy",
    "predicateLabel": "covered by",
}


def _contract_tier3_result() -> Tier3Result:
    """A Tier3Result whose supportingContent comes from the real #984 mapper.

    ``AgenticRetriever._supporting_content_with_drops`` applies the document-provenance filter
    (the graph-only chunk is not a citation) and ``_supporting_content_from_chunk``
    emits the Smithy fields plus the deprecated ``sourceDoc`` / ``label`` aliases.
    """
    document_chunk = ChunkResult(
        chunk_id="c-contract",
        text=_CONTRACT_CHUNK_TEXT,
        source_doc=_CONTRACT_SOURCE_DOC,
        source_doc_name="policy.pdf",
        relevance_score=0.81,
        label=_CONTRACT_LEGACY_LABEL,
    )
    graph_only_chunk = ChunkResult(
        chunk_id="g-statement",
        text="A graph-only statement.",
        source_doc="",
        relevance_score=0.5,
        uri="urn:Claim",
    )
    return Tier3Result(
        synthesized_answer="Filing deadline answer.",
        supporting_content=AgenticRetriever._supporting_content_with_drops(
            AccumulatedContext(chunks=[document_chunk, graph_only_chunk])
        )[0],
        graph_context=(
            {
                "uri": "urn:Claim",
                "label": "Claim",
                "type": "owl:Class",
                "properties": {
                    "jurisdiction": "EU",
                    "supportingStatements": encode_supporting_statements([_CONTRACT_GRAPH_STATEMENT]),
                },
                "relationships": (_CONTRACT_RELATIONSHIP,),
            },
        ),
        confidence=0.7,
        trace_steps=(),
    )


def _contract_orchestrator(*, deep_reasoning: bool) -> Orchestrator:
    orch = _make_orchestrator(tier2_success=False)
    if deep_reasoning:
        orch._agentic_retriever = AsyncMock()
        orch._agentic_retriever.resolve.return_value = _contract_tier3_result()
    else:
        orch._knowledge_retriever.resolve.return_value = _contract_tier3_result()
    return orch


def _mode_options(deep_reasoning: bool) -> dict:
    return {"mode": "deep-reasoning"} if deep_reasoning else {}


@pytest.mark.unit
class TestIncludeSupportingWireContract:
    """includeSupporting gates the #984 Smithy-shaped supportingContent as a whole.

    The fixtures above carry pre-shaped dicts. These go through the real mapper, so
    the deprecated aliases are on each item, and through the canonical graph
    mapping, so the top-level ``relationships`` list is on the response. The graph
    entity also carries ``supportingStatements``, the graph-only text #984 moved out
    of ``supportingContent``, which the opt-out has to drop as well.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("deep_reasoning", [False, True], ids=["standard", "deep-reasoning"])
    async def test_resolve_include_supporting_false_omits_contract_fields_and_aliases(self, deep_reasoning):
        orch = _contract_orchestrator(deep_reasoning=deep_reasoning)
        options = {**_mode_options(deep_reasoning), "includeSupporting": False}
        response = await orch.resolve(InvokeRequest(query="q", namespace="demo", options=options))

        result = _serialized_result(response)
        assert result["tier"] == 3
        assert result["synthesizedAnswer"] == "Filing deadline answer."
        assert "supportingContent" not in result
        # Neither the Smithy fields nor the deprecated aliases leak anywhere else.
        wire = json.dumps(result)
        for leaked in (
            '"sourceDoc"',
            '"sourceDocumentId"',
            '"sourceDocumentName"',
            '"relevanceScore"',
            _CONTRACT_SOURCE_DOC,
            _CONTRACT_CHUNK_TEXT,
            _CONTRACT_LEGACY_LABEL,
        ):
            assert leaked not in wire
        # The graph statement is retrieved text that was a supportingContent
        # item before #984, so it goes with the opt-out too.
        assert _CONTRACT_GRAPH_STATEMENT not in wire
        assert "supportingStatements" not in wire
        # The rest of graphContext is not governed by includeSupporting: the
        # entity, its other properties and the top-level relationships ship.
        [entity] = result["graphContext"]["entities"]
        assert entity["properties"] == {"jurisdiction": "EU"}
        assert result["graphContext"]["relationships"] == [_CONTRACT_RELATIONSHIP]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("deep_reasoning", [False, True], ids=["standard", "deep-reasoning"])
    @pytest.mark.parametrize("options", _INCLUDE_SUPPORTING_KEEPS)
    async def test_resolve_include_supporting_not_false_keeps_contract_fields_and_aliases(
        self, deep_reasoning, options
    ):
        orch = _contract_orchestrator(deep_reasoning=deep_reasoning)
        request = InvokeRequest(query="q", namespace="demo", options={**_mode_options(deep_reasoning), **options})
        response = await orch.resolve(request)

        result = _serialized_result(response)
        # Only the document-backed chunk is a citation; the graph-only one is not.
        assert result["supportingContent"] == [
            {
                "chunkId": "c-contract",
                "text": _CONTRACT_CHUNK_TEXT,
                "sourceDocumentId": _CONTRACT_SOURCE_DOC,
                "sourceDocumentName": "policy.pdf",
                "relevanceScore": 0.81,
                "sourceDoc": _CONTRACT_SOURCE_DOC,
                "label": _CONTRACT_LEGACY_LABEL,
            }
        ]
        [entity] = result["graphContext"]["entities"]
        assert entity["properties"] == {
            "jurisdiction": "EU",
            "supportingStatements": encode_supporting_statements([_CONTRACT_GRAPH_STATEMENT]),
        }
        assert result["graphContext"]["relationships"] == [_CONTRACT_RELATIONSHIP]


# ── startTier option ─────────────────────────────────────────────────────


@pytest.mark.unit
class TestOrchestratorStartTier:
    @pytest.mark.asyncio
    async def test_start_tier_skips_earlier_tiers(self):
        orch = _make_orchestrator(metric_found=True)
        request = InvokeRequest(query="What is revenue?", namespace="demo", options={"startTier": 2})
        response = await orch.resolve(request)
        # startTier=2 skips tier1, goes to tier2 (which succeeds with high confidence)
        assert response.result.tier == 2

    @pytest.mark.asyncio
    async def test_start_tier_3_skips_tier1_and_tier2(self):
        """startTier=3 skips both Tier 1 and Tier 2, goes directly to Tier 3."""
        orch = _make_orchestrator(metric_found=True, tier2_success=True)
        request = InvokeRequest(query="test", namespace="demo", options={"startTier": 3})
        response = await orch.resolve(request)

        assert response.result.tier == 3
        # Strategy should not have been called
        orch._metric_resolver.match.assert_not_awaited()


# ── Strategy Option Mapping ──────────────────────────────────────────────


@pytest.mark.unit
class TestStrategyOptionMapping:
    """Verify that tierOverride and options.strategy map to correct strategy selection."""

    def test_tier_override_2_maps_to_default_strategy(self):
        result = Orchestrator._resolve_strategy_selection({}, tier_override=2)
        from coa_serve.tier2.strategy import DEFAULT_STRATEGY

        assert result == DEFAULT_STRATEGY

    def test_tier_override_3_skips_structured_query(self):
        result = Orchestrator._resolve_strategy_selection({}, tier_override=3)
        assert result is None

    def test_tier_override_1_skips_structured_query(self):
        result = Orchestrator._resolve_strategy_selection({}, tier_override=1)
        assert result is None

    def test_explicit_strategy_option_takes_precedence(self):
        result = Orchestrator._resolve_strategy_selection({"strategy": "best"}, tier_override=2)
        assert result == StrategyOption.BEST

    def test_no_override_uses_default(self):
        result = Orchestrator._resolve_strategy_selection({}, tier_override=None)
        assert result == StrategyOption.NL_TO_SQL_FIRST

    def test_start_tier_above_2_skips(self):
        result = Orchestrator._resolve_strategy_selection({"startTier": 3}, tier_override=None)
        assert result is None


# ── Trace ────────────────────────────────────────────────────────────────


@pytest.mark.unit
class TestOrchestratorTrace:
    @pytest.mark.asyncio
    async def test_trace_includes_typed_steps(self):
        orch = _make_orchestrator()
        request = InvokeRequest(query="test", namespace="demo")
        response = await orch.resolve(request)

        for step in response.result.trace:
            assert step.step
            assert step.status
            assert step.duration_ms >= 0

    @pytest.mark.asyncio
    async def test_namespace_in_metadata(self):
        orch = _make_orchestrator()
        request = InvokeRequest(query="test", namespace="my-ns")
        response = await orch.resolve(request)

        assert response.result.metadata["namespace"] == "my-ns"


# ── Trace Completeness: Tier 1 ──────────────────────────────────────────


@pytest.mark.unit
class TestTraceCompletenessTier1:
    """A1: tier1_execute success carries row-count detail + toolUsed."""

    @pytest.mark.asyncio
    async def test_tier1_execute_has_detail_and_tool_used(self):
        orch = _make_orchestrator(metric_found=True)
        request = InvokeRequest(query="What is revenue?", namespace="demo")
        response = await orch.resolve(request)

        step = _find_step(response.result.trace, "t1.execute")
        assert step is not None
        assert step.status == "success"
        assert step.detail  # non-empty
        assert step.detail["rowCount"] == 1  # row_count=1 from the mock
        assert step.detail["timeoutSeconds"] == 35
        assert step.tool_used


# ── Trace Completeness: Tier 2 ──────────────────────────────────────────


@pytest.mark.unit
class TestTraceCompletenessTier2:
    """Tier 2 trace steps come from the strategy via context.trace."""

    @pytest.mark.asyncio
    async def test_embed_query_traced_with_tool_used(self):
        """when a Bedrock client is present, embedding generation is traced."""
        orch = _make_orchestrator(tier2_success=True)
        bedrock = AsyncMock()
        bedrock.embed.return_value = [0.1] * 8
        orch._bedrock_client = bedrock
        request = InvokeRequest(query="Show all claims", namespace="demo")
        response = await orch.resolve(request)

        step = _find_step(response.result.trace, "query.embed")
        assert step is not None and step.status == "success"
        assert step.tool_used == "bedrock"

    @pytest.mark.asyncio
    async def test_embed_query_failure_traced(self):
        """When embedding fails, error step is recorded but resolution continues."""
        orch = _make_orchestrator(tier2_success=True)
        bedrock = AsyncMock()
        bedrock.embed.side_effect = RuntimeError("Bedrock timeout")
        orch._bedrock_client = bedrock
        request = InvokeRequest(query="Show all claims", namespace="demo")
        response = await orch.resolve(request)

        step = _find_step(response.result.trace, "query.embed")
        assert step is not None and step.status == "error"
        assert step.tool_used == "bedrock"
        # Should still resolve (via strategy)
        assert response.result.tier == 2

    @pytest.mark.asyncio
    async def test_embed_query_error_detail_sanitized(self):
        """CWE-209: Bedrock embedding failure must NOT leak raw exception message to trace detail."""
        from botocore.exceptions import ClientError

        orch = _make_orchestrator(tier2_success=True)
        bedrock = AsyncMock()

        # Simulate a ClientError with sensitive infrastructure details
        error_resp = {
            "Error": {
                "Code": "AccessDeniedException",
                "Message": (
                    "User: arn:aws:iam::123456789012:assumed-role/BedrockRole/session "
                    "is not authorized to perform: bedrock:InvokeModel on resource: "
                    "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0"
                ),
            }
        }
        bedrock.embed.side_effect = ClientError(error_resp, "InvokeModel")
        orch._bedrock_client = bedrock
        request = InvokeRequest(query="Show all claims", namespace="demo")
        response = await orch.resolve(request)

        step = _find_step(response.result.trace, "query.embed")
        assert step is not None and step.status == "error"

        # detail should contain only the error type, not the full message
        assert isinstance(step.detail, dict)
        assert step.detail.get("error") == "ClientError"
        # Must NOT leak ARN, account ID, or role name
        assert "message" not in step.detail, "detail must not have 'message' key with raw exception"
        # Verify serialization doesn't leak it either
        import json

        serialized = json.dumps(step.model_dump(by_alias=True))
        assert "123456789012" not in serialized
        assert "arn:aws" not in serialized
        assert "BedrockRole" not in serialized


# ── Terminal Assembly Step ───────────────────────────────────────────────


@pytest.mark.unit
class TestTerminalAssemblyStep:
    """totalMs is set in metadata; no response_assembled step emitted."""

    @pytest.mark.asyncio
    async def test_tier1_no_response_assembled_step(self):
        orch = _make_orchestrator(metric_found=True)
        response = await orch.resolve(InvokeRequest(query="revenue?", namespace="demo"))
        step = _find_step(response.result.trace, "response_assembled")
        assert step is None, "response_assembled step must not be present"

    @pytest.mark.parametrize(
        ("tier2_success", "query"),
        [
            pytest.param(True, "Show all claims", id="tier2_no_response_assembled_step"),
            pytest.param(False, "Explain the data model", id="tier3_no_response_assembled_step"),
        ],
    )
    @pytest.mark.asyncio
    async def test_no_response_assembled_step(self, tier2_success, query):
        orch = _make_orchestrator(tier2_success=tier2_success)
        response = await orch.resolve(InvokeRequest(query=query, namespace="demo"))
        step = _find_step(response.result.trace, "response_assembled")
        assert step is None, "response_assembled step must not be present"


# ── AccessDeniedError Propagation from Strategy ─────────────────────────


@pytest.mark.unit
class TestWI122Tier2TerminalDeny:
    """Tier-2 authorization deny propagates AccessDeniedError and does NOT fall to Tier-3."""

    @pytest.mark.asyncio
    async def test_access_denied_from_strategy_propagates(self):
        """AccessDeniedError raised by strategy bubbles up without Tier 3 fallback."""
        orch = _make_orchestrator(
            strategy_side_effect=AccessDeniedError("Access denied to table(s): payroll"),
        )
        request = InvokeRequest(query="Show payroll", namespace="demo")

        with pytest.raises(AccessDeniedError):
            await orch.resolve(request)

        # No Tier-3 fall-through.
        orch._knowledge_retriever.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tier2_non_auth_failure_still_falls_to_tier3(self):
        """A non-auth Tier-2 failure (strategy returns None) still reaches Tier-3."""
        orch = _make_orchestrator(tier2_success=False)
        request = InvokeRequest(query="Why did processing spike?", namespace="demo")
        response = await orch.resolve(request)

        assert response.result.tier == 3
        orch._knowledge_retriever.resolve.assert_awaited()


# ── Tier 1 Firewall Terminal Deny ────────────────────────────────────────


@pytest.mark.unit
class TestWI122Tier1TerminalDeny:
    """Tier-1 evaluates the firewall before execute; deny is terminal."""

    @pytest.mark.asyncio
    async def test_tier1_firewall_denied_raises_before_execute(self):
        """Injected firewall denies -> AccessDeniedError, executor never called."""
        firewall = MagicMock(spec=SQLFirewall)
        firewall.evaluate.return_value = FirewallResult(
            denied=True, authorized_sql="", reason="Access denied to table(s): orders"
        )
        orch = _make_orchestrator(metric_found=True)
        orch._firewall = firewall
        request = InvokeRequest(query="What is revenue?", namespace="demo")

        with pytest.raises(AccessDeniedError):
            await orch.resolve(request)

        orch._query_executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tier1_allowed_executes_authorized_sql(self):
        """Firewall allows with authorized_sql -> that SQL is what the executor runs."""
        firewall = MagicMock(spec=SQLFirewall)
        firewall.evaluate.return_value = FirewallResult(
            denied=False, authorized_sql="SELECT sum(amount) FROM orders /*authz*/"
        )
        orch = _make_orchestrator(metric_found=True)
        orch._firewall = firewall
        request = InvokeRequest(query="What is revenue?", namespace="demo")

        response = await orch.resolve(request)

        assert response.result.tier == 1
        orch._query_executor.execute.assert_awaited_once()
        call = orch._query_executor.execute.call_args
        # First positional arg is the SQL to execute.
        assert call.args[0] == "SELECT sum(amount) FROM orders /*authz*/"

    @pytest.mark.asyncio
    async def test_tier1_empty_profile_fail_open_characterization(self):
        """Empty profile, REAL SQLFirewall -> allowed -> tier 1 (sparse opt-in default)."""
        orch = _make_orchestrator(metric_found=True)
        orch._firewall = SQLFirewall()
        request = InvokeRequest(query="What is revenue?", namespace="demo", profile={})

        response = await orch.resolve(request)

        assert response.result.tier == 1


# ── Constructor Back-Compat ──────────────────────────────────────────────


@pytest.mark.unit
class TestWI122ConstructorBackCompat:
    """AUDIT: existing constructions without a firewall arg still work."""

    def test_orchestrator_defaults_firewall(self):
        orch = _make_orchestrator()
        # No firewall passed by _make_orchestrator -> a default SQLFirewall is built.
        assert isinstance(orch._firewall, SQLFirewall)


# ── Source-composition tier gating ────────────────────────────────────────


def _registry_with_composition(*, has_structured_source, has_unstructured_source, unknown=False, raises=None):
    """Build a mock SourcesRegistry whose get_source_composition returns a fixed
    SourceComposition (or raises)."""
    from coa_serve.clients.sources_registry import SourceComposition

    registry = MagicMock()
    if raises is not None:
        registry.get_source_composition = AsyncMock(side_effect=raises)
    elif unknown:
        registry.get_source_composition = AsyncMock(return_value=SourceComposition.unknown_composition())
    else:
        registry.get_source_composition = AsyncMock(
            return_value=SourceComposition(
                has_structured_source=has_structured_source, has_unstructured_source=has_unstructured_source
            )
        )
    return registry


def _backend_registry(*backends, has_unstructured_source=False):
    from coa_serve.clients.sources_registry import SourceComposition

    registry = MagicMock()
    registry.get_source_composition = AsyncMock(
        return_value=SourceComposition(
            has_structured_source=bool(backends),
            has_unstructured_source=has_unstructured_source,
            structured_backends=frozenset(backends),
        )
    )
    return registry


def _spy_tier(orch):
    """Wrap the structured tier's resolve to capture the backends it is given."""
    real = orch._structured_query_tier.resolve
    spy = AsyncMock(side_effect=real)
    orch._structured_query_tier.resolve = spy
    return spy


@pytest.mark.unit
class TestStructuredBackendRouting:
    """Composition → which tiers run and which Tier-2 strategies are eligible."""

    SQL = StructuredBackend.SQL
    GRAPH = StructuredBackend.RDF_SPARQL

    async def test_graph_only_namespace_without_graph_tier1_skips_the_sql_steps(self):
        """The SQL fragment and legacy steps need a SQL backend; with no graph route Tier 1 is gated out, as on main."""
        orch, parts = _make_orchestrator(
            metric_found=True, sources_registry=_backend_registry(self.GRAPH), return_parts=True
        )
        tier1 = AsyncMock(side_effect=orch._run_tier1)
        orch._run_tier1 = tier1
        spy = _spy_tier(orch)
        await orch.resolve(InvokeRequest(query="q", namespace="ns-graph"))
        tier1.assert_not_awaited()
        parts["metric_resolver"].match.assert_not_called()
        assert spy.call_args.kwargs["structured_backends"] == {self.GRAPH}

    async def test_graph_only_namespace_gives_tier3_no_structured_tools(self):
        """Tier 3's structured tools are SQL/Ontop-backed, so a graph-only namespace withholds them."""
        orch = _make_orchestrator(sources_registry=_backend_registry(self.GRAPH, has_unstructured_source=True))
        orch._structured_query_tier.resolve = AsyncMock(return_value=None)
        tier3 = AsyncMock(side_effect=NoResultError("none"))
        orch._run_tier3 = tier3
        with pytest.raises(NoResultError):
            await orch.resolve(InvokeRequest(query="q", namespace="ns-graph"))
        assert tier3.call_args.kwargs["has_structured_source"] is False

    async def test_mixed_namespace_keeps_tier1_and_selects_both(self):
        orch, parts = _make_orchestrator(sources_registry=_backend_registry(self.SQL, self.GRAPH), return_parts=True)
        spy = _spy_tier(orch)
        await orch.resolve(InvokeRequest(query="q", namespace="ns-mixed"))
        parts["metric_resolver"].match.assert_awaited()
        assert spy.call_args.kwargs["structured_backends"] == {self.SQL, self.GRAPH}

    async def test_a_tier2_pin_on_a_graph_namespace_keeps_the_graph_backend(self):
        orch = _make_orchestrator(sources_registry=_backend_registry(self.GRAPH))
        spy = _spy_tier(orch)
        # The only registered strategy here is a SQL one, so nothing is eligible and
        # the pinned tier reports "no result" rather than running a SQL strategy.
        with pytest.raises(NoResultError):
            await orch.resolve(InvokeRequest(query="q", namespace="ns-graph", options={"tierOverride": 2}))
        assert spy.call_args.kwargs["structured_backends"] == {self.GRAPH}

    async def test_an_unknown_composition_selects_the_sql_default(self):
        orch = _make_orchestrator(
            sources_registry=_registry_with_composition(
                has_structured_source=True, has_unstructured_source=True, unknown=True
            )
        )
        spy = _spy_tier(orch)
        await orch.resolve(InvokeRequest(query="q", namespace="ns"))
        assert spy.call_args.kwargs["structured_backends"] == {self.SQL}

    def _graph_answer_orchestrator(self):
        orch = _make_orchestrator(sources_registry=_backend_registry(self.GRAPH))
        orch._structured_query_tier.resolve = AsyncMock(
            return_value=StrategyResult(
                sql="",
                rows=[{"ticket": "t1"}],
                columns=["ticket"],
                confidence=0.85,
                strategy_name=StrategyOption.NL_TO_SPARQL,
                trace_steps=[],
                data_source_id="src-g1",
                row_count=1,
                sparql="SELECT ?ticket WHERE { ?ticket ?p ?o } LIMIT 10",
            )
        )
        return orch

    async def test_a_sparql_answer_names_its_graph_source_and_carries_no_sql(self):
        from coa_serve.schema_visibility import FULL_VISIBILITY, schema_visibility_scope

        orch = self._graph_answer_orchestrator()
        # The generated SPARQL is returned only to a caller holding viewOntology.
        with schema_visibility_scope("ns-graph", FULL_VISIBILITY):
            response = await orch.resolve(
                InvokeRequest(query="q", namespace="ns-graph", options={"includeDebugInfo": True})
            )
        result = response.result
        assert result.tier == 2
        assert result.query_used is None
        assert result.sparql_generated.startswith("SELECT ?ticket")
        assert result.data_sources == ["src-g1"]
        assert result.metadata["strategy"] == StrategyOption.NL_TO_SPARQL
        assert result.result_rows == [{"ticket": "t1"}]

    async def test_a_sparql_answer_withholds_the_sparql_from_a_schema_blind_caller(self):
        from coa_serve.schema_visibility import NO_VISIBILITY, schema_visibility_scope

        orch = self._graph_answer_orchestrator()
        with schema_visibility_scope("ns-graph", NO_VISIBILITY):
            response = await orch.resolve(
                InvokeRequest(query="q", namespace="ns-graph", options={"includeDebugInfo": True})
            )
        result = response.result
        assert result.tier == 2
        assert result.query_used is None
        assert result.sparql_generated is None
        assert result.result_rows == [{"ticket": "t1"}]


@pytest.mark.unit
class TestSourceCompositionGating:
    """Skip inapplicable tiers based on a namespace's source composition.

    - document-only (no DATABASE) → Tier 1 + Tier 2 skipped, Tier 3 runs WITH vector.
    - structured-only (no DOCUMENTS) → Tier 3 vector search skipped (embedding
      not passed to Tier 3), Tier 1 + Tier 2 still run.
    - mixed / unknown / explicit override → nothing skipped (fail-open).
    """

    @staticmethod
    def _attach_bedrock(orch):
        """Give the orchestrator a mock Bedrock client so query embedding is
        generated (default _make_orchestrator omits it)."""
        bedrock = AsyncMock()
        bedrock.embed.return_value = [0.1] * 8
        orch._bedrock_client = bedrock
        return orch

    @pytest.mark.asyncio
    async def test_document_only_skips_tier1_and_tier2(self):
        """No DATABASE source → Tier 1 metric resolver AND Tier 2 strategy are never
        called (both need a relational source); falls straight to Tier 3."""
        registry = _registry_with_composition(has_structured_source=False, has_unstructured_source=True)
        orch, parts = _make_orchestrator(tier2_success=True, sources_registry=registry, return_parts=True)
        self._attach_bedrock(orch)
        request = InvokeRequest(query="Tell me about BankingProcess", namespace="doc-only")
        response = await orch.resolve(request)

        # Both Tier 1 and Tier 2 skipped despite a would-be-successful strategy, so we land on Tier 3.
        assert response.result.tier == 3
        parts["metric_resolver"].match.assert_not_awaited()
        parts["strategy_resolve"].assert_not_awaited()
        # Tier 3 received a real embedding (vector search NOT skipped for doc-only).
        _, kwargs = parts["knowledge_retriever"].resolve.call_args
        assert kwargs["embedding"] is not None

    @pytest.mark.asyncio
    async def test_structured_only_skips_tier3_vector(self):
        """No DOCUMENTS source → Tier 3 receives embedding=None so vector search self-skips,
        but Tier 2 still runs normally."""
        registry = _registry_with_composition(has_structured_source=True, has_unstructured_source=False)
        # tier2 fails so we fall through to Tier 3 and can inspect its embedding arg.
        orch, parts = _make_orchestrator(tier2_success=False, sources_registry=registry, return_parts=True)
        self._attach_bedrock(orch)
        request = InvokeRequest(query="anything", namespace="db-only")
        response = await orch.resolve(request)

        assert response.result.tier == 3
        # Tier 1 and Tier 2 still ran — not skipped for structured-only.
        parts["metric_resolver"].match.assert_awaited()
        parts["strategy_resolve"].assert_awaited()
        # Vector search is disabled by passing embedding=None into Tier 3.
        _, kwargs = parts["knowledge_retriever"].resolve.call_args
        assert kwargs["embedding"] is None

    @pytest.mark.asyncio
    async def test_mixed_namespace_skips_nothing(self):
        """Both source types present → run everything (Tier 2 executes)."""
        registry = _registry_with_composition(has_structured_source=True, has_unstructured_source=True)
        orch, parts = _make_orchestrator(tier2_success=True, sources_registry=registry, return_parts=True)
        request = InvokeRequest(query="q", namespace="mixed")
        response = await orch.resolve(request)

        # Tier 2 ran and produced the answer.
        assert response.result.tier == 2
        parts["strategy_resolve"].assert_awaited()

    @pytest.mark.asyncio
    async def test_unknown_composition_fails_open(self):
        """Registry returns unknown (error/timeout) → nothing skipped."""
        registry = _registry_with_composition(has_structured_source=False, has_unstructured_source=False, unknown=True)
        orch, parts = _make_orchestrator(tier2_success=True, sources_registry=registry, return_parts=True)
        request = InvokeRequest(query="q", namespace="ns")
        response = await orch.resolve(request)

        # unknown → treated as has-everything → Tier 2 runs.
        assert response.result.tier == 2
        parts["strategy_resolve"].assert_awaited()

    @pytest.mark.asyncio
    async def test_lookup_exception_fails_open(self):
        """An unexpected error from the registry must fail open (run all tiers)."""
        registry = _registry_with_composition(
            has_structured_source=False, has_unstructured_source=True, raises=RuntimeError("ddb boom")
        )
        orch, parts = _make_orchestrator(tier2_success=True, sources_registry=registry, return_parts=True)
        request = InvokeRequest(query="q", namespace="ns")
        response = await orch.resolve(request)

        assert response.result.tier == 2
        parts["strategy_resolve"].assert_awaited()

    @pytest.mark.asyncio
    async def test_explicit_tier_override_bypasses_gating(self):
        """A user tierOverride is intent — gating must not override it. tierOverride=2
        on a document-only namespace still runs Tier 2. The registry IS read, but only
        to select strategies by backend; an empty backend set keeps the SQL default."""
        registry = _registry_with_composition(has_structured_source=False, has_unstructured_source=True)
        orch, parts = _make_orchestrator(tier2_success=True, sources_registry=registry, return_parts=True)
        request = InvokeRequest(query="q", namespace="doc-only", options={"tierOverride": 2})
        response = await orch.resolve(request)

        assert response.result.tier == 2
        parts["strategy_resolve"].assert_awaited()
        registry.get_source_composition.assert_awaited()

    @pytest.mark.asyncio
    async def test_no_registry_skips_nothing(self):
        """No registry configured → feature inert, Tier 2 runs as before."""
        orch, parts = _make_orchestrator(tier2_success=True, sources_registry=None, return_parts=True)
        request = InvokeRequest(query="q", namespace="ns")
        response = await orch.resolve(request)

        assert response.result.tier == 2
        parts["strategy_resolve"].assert_awaited()

    @pytest.mark.asyncio
    async def test_document_only_records_routing_trace(self):
        """A skip is surfaced in the trace via ROUTING_SELECT."""
        registry = _registry_with_composition(has_structured_source=False, has_unstructured_source=True)
        orch = _make_orchestrator(tier2_success=True, sources_registry=registry)
        trace = TraceCollector()
        request = InvokeRequest(query="q", namespace="doc-only")
        await orch.resolve(request, trace=trace)

        step = _find_step(trace.steps, "routing.select")
        assert step is not None
        # Document-only gates BOTH Tier 1 and Tier 2 (no DATABASE source).
        assert "tier1" in step.detail["skipped"]
        assert "tier2" in step.detail["skipped"]


@pytest.mark.unit
class TestTierGating:
    """The TierGating value object — pure mapping logic, no orchestrator needed."""

    @staticmethod
    def _composition(*, has_structured_source, has_unstructured_source):
        from coa_serve.clients.sources_registry import SourceComposition

        return SourceComposition(
            has_structured_source=has_structured_source, has_unstructured_source=has_unstructured_source
        )

    def test_default_skips_nothing(self):
        g = TierGating()
        assert (g.skip_tier1, g.skip_tier2, g.skip_tier3_vector_search) == (False, False, False)
        assert g.any_skipped is False
        assert g.skipped == []

    def test_document_only_gates_tier1_and_tier2_together(self):
        """No DATABASE source → Tier 1 and Tier 2 gate as one (they must never drift)."""
        g = TierGating.from_composition(self._composition(has_structured_source=False, has_unstructured_source=True))
        assert g.skip_tier1 is True
        assert g.skip_tier2 is True
        assert g.skip_tier3_vector_search is False
        assert g.skipped == ["tier1", "tier2"]

    def test_structured_only_gates_only_vector_search(self):
        g = TierGating.from_composition(self._composition(has_structured_source=True, has_unstructured_source=False))
        assert (g.skip_tier1, g.skip_tier2) == (False, False)
        assert g.skip_tier3_vector_search is True
        # Label matches the t3.vector_search trace step id, distinct from a whole-tier skip.
        assert g.skipped == ["tier3_vector_search"]

    def test_mixed_skips_nothing(self):
        g = TierGating.from_composition(self._composition(has_structured_source=True, has_unstructured_source=True))
        assert g.any_skipped is False
        assert g.skipped == []

    @pytest.mark.parametrize(
        ("backends", "graph_tier1", "skip_tier1", "has_sql_backend"),
        [
            ({StructuredBackend.RDF_SPARQL}, True, False, False),
            ({StructuredBackend.RDF_SPARQL}, False, True, False),
            ({StructuredBackend.SQL}, True, False, True),
            ({StructuredBackend.SQL}, False, False, True),
            ({StructuredBackend.SQL, StructuredBackend.RDF_SPARQL}, True, False, True),
            ({StructuredBackend.SQL, StructuredBackend.RDF_SPARQL}, False, False, True),
            (set(), True, True, False),
        ],
    )
    def test_tier1_needs_a_sql_backend_or_a_graph_one_with_graph_tier1(
        self, backends, graph_tier1, skip_tier1, has_sql_backend
    ):
        """Tier 1 runs for a graph backend only when graph Tier 1 is configured; its SQL steps need a SQL backend."""
        from coa_serve.clients.sources_registry import SourceComposition

        g = TierGating.from_composition(
            SourceComposition(
                has_structured_source=bool(backends),
                has_unstructured_source=False,
                structured_backends=frozenset(backends),
            ),
            graph_tier1=graph_tier1,
        )
        assert (g.skip_tier1, g.has_sql_backend) == (skip_tier1, has_sql_backend)

    def test_unknown_backends_keep_the_sql_default(self):
        assert TierGating().has_sql_backend is True


@pytest.mark.unit
class TestTier2SkipEvaluatorHook:
    """Orchestrator's guarded call into an optional Tier2SkipEvaluator.

    Only a SKIP decision prunes Tier 2; RUN/ABSTAIN run it. The evaluator is not
    consulted when an override is set or when namespace-level gating already skipped
    Tier 2, and its absence (None) is a pure no-op.
    """

    @staticmethod
    def _evaluator(decision):
        ev = MagicMock()
        ev.should_skip_tier2 = AsyncMock(return_value=decision)
        return ev

    @pytest.mark.asyncio
    async def test_skip_decision_skips_tier2(self):
        from coa_serve.tier2.skip import Tier2SkipDecision

        ev = self._evaluator(Tier2SkipDecision.SKIP)
        orch, parts = _make_orchestrator(tier2_success=True, tier2_skip_evaluator=ev, return_parts=True)
        response = await orch.resolve(InvokeRequest(query="what does the policy say?", namespace="mixed"))

        assert response.result.tier == 3  # Tier 2 pruned → falls to Tier 3
        parts["strategy_resolve"].assert_not_awaited()
        ev.should_skip_tier2.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_decision_runs_tier2(self):
        from coa_serve.tier2.skip import Tier2SkipDecision

        ev = self._evaluator(Tier2SkipDecision.RUN)
        orch, parts = _make_orchestrator(tier2_success=True, tier2_skip_evaluator=ev, return_parts=True)
        response = await orch.resolve(InvokeRequest(query="q", namespace="mixed"))

        assert response.result.tier == 2
        parts["strategy_resolve"].assert_awaited()

    @pytest.mark.asyncio
    async def test_abstain_decision_runs_tier2(self):
        from coa_serve.tier2.skip import Tier2SkipDecision

        ev = self._evaluator(Tier2SkipDecision.ABSTAIN)
        orch, parts = _make_orchestrator(tier2_success=True, tier2_skip_evaluator=ev, return_parts=True)
        response = await orch.resolve(InvokeRequest(query="q", namespace="mixed"))

        assert response.result.tier == 2
        parts["strategy_resolve"].assert_awaited()

    @pytest.mark.asyncio
    async def test_tier_override_bypasses_evaluator(self):
        from coa_serve.tier2.skip import Tier2SkipDecision

        ev = self._evaluator(Tier2SkipDecision.SKIP)
        orch, parts = _make_orchestrator(tier2_success=True, tier2_skip_evaluator=ev, return_parts=True)
        response = await orch.resolve(InvokeRequest(query="q", namespace="mixed", options={"tierOverride": 2}))

        assert response.result.tier == 2
        ev.should_skip_tier2.assert_not_called()

    @pytest.mark.asyncio
    async def test_explicit_strategy_pin_bypasses_evaluator(self):
        """An explicit options['strategy'] is user intent — a SKIP must not override
        it (regression guard for the reviewed strategy-pin bug)."""
        from coa_serve.tier2.skip import Tier2SkipDecision
        from coa_serve.tier2.strategy import StrategyOption

        ev = self._evaluator(Tier2SkipDecision.SKIP)
        orch, parts = _make_orchestrator(tier2_success=True, tier2_skip_evaluator=ev, return_parts=True)
        # Pin ONTOP — the strategy the mock StructuredQueryTier registers.
        response = await orch.resolve(
            InvokeRequest(query="q", namespace="mixed", options={"strategy": StrategyOption.ONTOP})
        )

        assert response.result.tier == 2  # explicitly-pinned Tier 2 still runs
        parts["strategy_resolve"].assert_awaited()
        ev.should_skip_tier2.assert_not_called()

    @pytest.mark.asyncio
    async def test_evaluator_not_consulted_when_namespace_gating_already_skipped_tier2(self):
        """A structured-only namespace already skips Tier 2 via namespace-level gating;
        the per-query evaluator must not run (nothing to prune, no wasted AOSS search)."""
        from coa_serve.tier2.skip import Tier2SkipDecision

        registry = _registry_with_composition(has_structured_source=False, has_unstructured_source=True)
        ev = self._evaluator(Tier2SkipDecision.SKIP)
        orch, parts = _make_orchestrator(
            tier2_success=True, sources_registry=registry, tier2_skip_evaluator=ev, return_parts=True
        )
        await orch.resolve(InvokeRequest(query="q", namespace="doc-only"))
        ev.should_skip_tier2.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_evaluator_is_noop(self):
        orch, parts = _make_orchestrator(tier2_success=True, tier2_skip_evaluator=None, return_parts=True)
        response = await orch.resolve(InvokeRequest(query="q", namespace="mixed"))
        assert response.result.tier == 2
        parts["strategy_resolve"].assert_awaited()


@pytest.mark.unit
class TestEmbedQuerySecurity:
    """CWE-209: an embedding failure must not leak raw exception detail into the
    client-facing trace (only the exception type). Full detail stays in server logs.
    Preserves the coverage of the removed test_router_security.py on the live path."""

    @pytest.mark.asyncio
    async def test_embed_failure_trace_omits_raw_exception_string(self):
        orch = _make_orchestrator(tier2_success=False)
        secret = "arn:aws:iam::123456789012:role/secret-role at vpc-0abc"
        bedrock = AsyncMock()
        bedrock.embed.side_effect = RuntimeError(secret)
        orch._bedrock_client = bedrock

        trace = TraceCollector()
        await orch._embed_query("q", tier_override=None, trace=trace)

        step = _find_step(trace.steps, "query.embed")
        assert step is not None and step.status == "error"
        assert step.detail == {"error": "RuntimeError"}
        assert secret not in str(step.detail)


def _base_vector_hit(entity_type, entity_uri, hit_id="h1", score=0.9):
    """Build a base VectorHit (clients/base.py) as the OpenSearch vector client
    returns it — entity type + URI live in metadata, NOT as typed fields."""
    from coa_serve.clients.base import VectorHit

    return VectorHit(
        id=hit_id,
        text=entity_type,
        score=score,
        metadata={"entity_type": entity_type, "entity_uri": entity_uri},
    )


@pytest.mark.unit
class TestResolveSeedUris:
    """U1 (Change 1): _resolve_seed_uris mirrors the Tier-2 ontology-concept
    vector search and returns class + property URIs from base VectorHits.
    Fail-open: returns [] (no crash) when index/embedding/client is missing."""

    @pytest.mark.asyncio
    async def test_returns_class_and_property_uris(self):
        vector_client = AsyncMock()
        vector_client.search.return_value = [
            _base_vector_hit("class", "http://ex.org/Claim"),
            _base_vector_hit("property", "http://ex.org/covers", hit_id="h2"),
            _base_vector_hit("metric", "http://ex.org/revenue", hit_id="h3"),  # excluded
            _base_vector_hit("class", "", hit_id="h4"),  # empty URI dropped
        ]
        orch = _make_orchestrator(vector_client=vector_client, oss_ontology_index="scl-onto")

        uris = await orch._resolve_seed_uris([0.1] * 10, "insurance")

        assert uris == ["http://ex.org/Claim", "http://ex.org/covers"]
        vector_client.search.assert_awaited_once()
        # search must be scoped to the ontology index for this namespace
        _, kwargs = vector_client.search.call_args
        assert kwargs["index"] and "insurance" in kwargs["index"]

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_index(self):
        vector_client = AsyncMock()
        orch = _make_orchestrator(vector_client=vector_client, oss_ontology_index=None)
        assert await orch._resolve_seed_uris([0.1] * 10, "ns") == []
        vector_client.search.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_embedding(self):
        vector_client = AsyncMock()
        orch = _make_orchestrator(vector_client=vector_client, oss_ontology_index="scl-onto")
        assert await orch._resolve_seed_uris(None, "ns") == []
        vector_client.search.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_vector_client(self):
        orch = _make_orchestrator(vector_client=None, oss_ontology_index="scl-onto")
        assert await orch._resolve_seed_uris([0.1] * 10, "ns") == []

    @pytest.mark.asyncio
    async def test_search_failure_is_fail_open(self):
        vector_client = AsyncMock()
        vector_client.search.side_effect = RuntimeError("aoss down")
        orch = _make_orchestrator(vector_client=vector_client, oss_ontology_index="scl-onto")
        assert await orch._resolve_seed_uris([0.1] * 10, "ns") == []

    @pytest.mark.asyncio
    async def test_search_timeout_is_fail_open(self):
        """A slow AOSS query is bounded by the Tier-3 vector timeout (not the 60s
        client default); a timeout fails open to [] (keyword-branch fallback)."""
        from unittest.mock import patch

        async def _never(*args, **kwargs):
            await asyncio.sleep(3600)

        vector_client = AsyncMock()
        vector_client.search = _never
        orch = _make_orchestrator(vector_client=vector_client, oss_ontology_index="scl-onto")

        with patch("coa_serve.orchestrator.VECTOR_SEARCH_TIMEOUT_S", 0.01):
            assert await orch._resolve_seed_uris([0.1] * 10, "ns") == []


@pytest.mark.unit
class TestRunTier3SeedsEntityUris:
    """U2 (Change 1, Cause A regression guard): _run_tier3 passes non-empty
    entity_uris into knowledge_retriever.resolve() when the seed search yields
    hits, and None when it yields nothing (keyword fallback)."""

    @pytest.mark.asyncio
    async def test_run_tier3_passes_seed_uris_when_present(self):
        vector_client = AsyncMock()
        vector_client.search.return_value = [_base_vector_hit("class", "http://ex.org/Claim")]
        orch, parts = _make_orchestrator(return_parts=True, vector_client=vector_client, oss_ontology_index="scl-onto")

        await orch._run_tier3(
            "契約と請求の関係は？",
            "insurance",
            TraceCollector(),
            seed_embedding=[0.1] * 10,
        )

        _, kwargs = parts["knowledge_retriever"].resolve.call_args
        assert kwargs["entity_uris"] == ["http://ex.org/Claim"]

    @pytest.mark.asyncio
    async def test_run_tier3_passes_none_when_no_seed_hits(self):
        vector_client = AsyncMock()
        vector_client.search.return_value = []
        orch, parts = _make_orchestrator(return_parts=True, vector_client=vector_client, oss_ontology_index="scl-onto")

        await orch._run_tier3("What is the SLA?", "insurance", TraceCollector(), seed_embedding=[0.1] * 10)

        _, kwargs = parts["knowledge_retriever"].resolve.call_args
        assert kwargs["entity_uris"] is None


@pytest.mark.unit
class TestResolveIncludeArtifacts:
    """Gating B (ADR: decompose-viewnamespace-schema-visibility): the SQL artifact
    is returned only when the caller opted in (includeDebugInfo) AND holds
    ``viewSource``; the SPARQL artifact only when opted in AND holds
    ``viewOntology``. The two rights are independent — a schema-blind
    ``data-analyst`` (denied both) gets neither, even with the flag set.
    """

    _NS = "ns-1166"

    def _orch_with_real_cedar(self, *, fail_open_no_roles=False):
        from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer

        orch = _make_orchestrator()
        assert isinstance(orch, Orchestrator)  # return_parts=False → single orchestrator
        orch._firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=fail_open_no_roles))
        return orch

    def _profile(self, role, role_ns=None):
        """A profile holding ``role`` on ``role_ns`` (defaults to the test namespace)."""
        return {"userId": "u", "resourceRoles": [{"role": role, "resourceUID": role_ns or self._NS}]}

    # ── flag-off short circuits (both artifacts) ──────────────────────────
    def test_flag_off_short_circuits_to_false(self):
        """No opt-in → False for both artifacts without consulting Cedar."""
        orch = self._orch_with_real_cedar()
        owner = self._profile("namespace-owner")
        assert orch._resolve_include_sql({}, self._NS, owner) is False
        assert orch._resolve_include_sparql({}, self._NS, owner) is False
        assert orch._resolve_include_sql({"includeDebugInfo": False}, self._NS, owner) is False
        assert orch._resolve_include_sparql({"includeDebugInfo": False}, self._NS, owner) is False

    # ── a schema-visible role gets both artifacts ─────────────────────────
    def test_schema_role_gets_both_artifacts(self):
        """Opt-in + a role holding viewSource AND viewOntology → both allowed."""
        orch = self._orch_with_real_cedar()
        opts = {"includeDebugInfo": True}
        # namespace-owner is wildcard and holds every action incl. the two new ones.
        owner = self._profile("namespace-owner")
        assert orch._resolve_include_sql(opts, self._NS, owner) is True
        assert orch._resolve_include_sparql(opts, self._NS, owner) is True

    # ── the schema-blind analyst gets NEITHER (the core of the ADR) ───────
    def test_schema_blind_analyst_gets_neither_artifact(self):
        """NEGATIVE CONTROL: data-analyst holds query but NOT viewSource/viewOntology,
        so both artifacts are stripped even with includeDebugInfo=true."""
        orch = self._orch_with_real_cedar()
        opts = {"includeDebugInfo": True}
        analyst = self._profile("data-analyst")
        assert orch._resolve_include_sql(opts, self._NS, analyst) is False
        assert orch._resolve_include_sparql(opts, self._NS, analyst) is False

    def test_wrong_namespace_returns_false(self):
        """A role held on a DIFFERENT namespace grants neither artifact here."""
        orch = self._orch_with_real_cedar()
        opts = {"includeDebugInfo": True}
        owner_elsewhere = self._profile("namespace-owner", role_ns="other-ns")
        assert orch._resolve_include_sql(opts, self._NS, owner_elsewhere) is False
        assert orch._resolve_include_sparql(opts, self._NS, owner_elsewhere) is False

    def test_no_roles_prod_returns_false(self):
        """Opt-in + no resolved roles in prod → fail-closed, neither artifact."""
        orch = self._orch_with_real_cedar(fail_open_no_roles=False)
        opts = {"includeDebugInfo": True}
        assert orch._resolve_include_sql(opts, self._NS, {"userId": "u"}) is False
        assert orch._resolve_include_sparql(opts, self._NS, {"userId": "u"}) is False

    def test_none_options_returns_false(self):
        orch = self._orch_with_real_cedar()
        owner = self._profile("namespace-owner")
        assert orch._resolve_include_sql(None, self._NS, owner) is False
        assert orch._resolve_include_sparql(None, self._NS, owner) is False


@pytest.mark.unit
class TestArtifactVisibilityEndToEnd:
    """End-to-end through ``resolve()`` (orchestrator → firewall → Cedar →
    assembler → response): gating B decides whether the assembled response
    actually carries query_used (viewSource) / sparql_generated (viewOntology)."""

    def _real_cedar_orch(self):
        from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer

        orch = _make_orchestrator(tier2_success=True, tier2_ontop_assembly=True)
        assert isinstance(orch, Orchestrator)
        orch._firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
        return orch

    @pytest.mark.asyncio
    async def test_schema_role_sees_both_artifacts(self):
        """A namespace-owner (wildcard — holds viewSource AND viewOntology) opting
        in gets the SQL/SPARQL in the assembled response — the gate must not
        over-block a role that can already see the schema."""
        orch = self._real_cedar_orch()
        request = InvokeRequest(
            query="Show all claims",
            namespace="demo",
            options={"tierOverride": 2, "includeDebugInfo": True},
            profile={"userId": "u", "resourceRoles": [{"role": "namespace-owner", "resourceUID": "demo"}]},
        )
        response = await orch.resolve(request)
        assert response.result.query_used == "SELECT id FROM claims"
        assert response.result.sparql_generated == "SELECT ?x WHERE { ?x a :Claim }"

    @pytest.mark.asyncio
    async def test_schema_blind_analyst_artifacts_stripped(self):
        """NEGATIVE CONTROL end-to-end: a data-analyst admitted to query but
        denied viewSource/viewOntology opts in, yet the assembled response omits
        both artifacts. Proves gating B is enforced at assembly, not at the flag."""
        orch = self._real_cedar_orch()
        request = InvokeRequest(
            query="Show all claims",
            namespace="demo",
            options={"tierOverride": 2, "includeDebugInfo": True},
            profile={"userId": "u", "resourceRoles": [{"role": "data-analyst", "resourceUID": "demo"}]},
        )
        response = await orch.resolve(request)
        # Query succeeded (admitted) ...
        assert response.result.tier == 2
        assert response.result.result_rows == [{"id": "1"}]
        # ... but both artifacts are withheld because viewSource/viewOntology are denied.
        assert response.result.query_used is None
        assert response.result.sparql_generated is None

    @pytest.mark.asyncio
    async def test_independent_rights_sql_only(self):
        """Gating B is INDEPENDENT: a caller holding viewSource but NOT
        viewOntology (modeled via a divergent authorizer) sees the SQL artifact
        but not the SPARQL one — the two rights are not collapsed."""

        class _SourceOnlyAuthorizer:
            """Admits query + viewSource, denies viewOntology."""

            def authorize(self, **kwargs):
                from coa_serve.tier2.cedar_authorizer import CedarDecision

                return CedarDecision(allowed=True)

            def can_view_source(self, **kwargs):
                return True

            def can_view_ontology(self, **kwargs):
                return False

        orch = _make_orchestrator(tier2_success=True, tier2_ontop_assembly=True)
        assert isinstance(orch, Orchestrator)
        orch._firewall = SQLFirewall(cedar_authorizer=_SourceOnlyAuthorizer())
        request = InvokeRequest(
            query="Show all claims",
            namespace="demo",
            options={"tierOverride": 2, "includeDebugInfo": True},
            profile={"userId": "u", "resourceRoles": [{"role": "custom", "resourceUID": "demo"}]},
        )
        response = await orch.resolve(request)
        assert response.result.query_used == "SELECT id FROM claims"  # viewSource → SQL shown
        assert response.result.sparql_generated is None  # viewOntology denied → SPARQL withheld

    # ── Tier-1 metric + Deep Reasoning (Tier-3) paths are gated too ────────

    @staticmethod
    def _source_only_authorizer():
        from coa_serve.tier2.cedar_authorizer import CedarDecision

        class _SourceOnly:
            def authorize(self, **kwargs):
                return CedarDecision(allowed=True)

            def can_view_source(self, **kwargs):
                return True

            def can_view_ontology(self, **kwargs):
                return False

        return _SourceOnly()

    @staticmethod
    def _dr_orch(firewall):
        orch = _make_orchestrator()
        orch._agentic_retriever = AsyncMock()
        orch._agentic_retriever.resolve.return_value = Tier3Result(
            synthesized_answer="Answer from executed queries.",
            supporting_content=(),
            graph_context=(),
            confidence=0.7,
            trace_steps=(),
            query_used="SELECT revenue FROM t",
            sparql_generated="SELECT ?r WHERE { ?x :revenue ?r }",
        )
        orch._firewall = firewall
        return orch

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("role", "sees_sql"), [("namespace-owner", True), ("data-analyst", False)])
    async def test_tier1_metric_sql_gated_on_view_source(self, role, sees_sql):
        from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer

        orch = _make_orchestrator(metric_found=True)
        orch._firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
        response = await orch.resolve(
            InvokeRequest(
                query="What is revenue?",
                namespace="demo",
                options={"includeDebugInfo": True},
                profile={"userId": "u", "resourceRoles": [{"role": role, "resourceUID": "demo"}]},
            )
        )
        assert response.result.tier == 1
        assert response.result.result_rows == [{"total": 42000}]  # query still answered
        expected = "SELECT sum(amount) FROM orders" if sees_sql else None
        assert response.result.query_used == expected

    @pytest.mark.asyncio
    async def test_deep_reasoning_schema_blind_analyst_gets_neither(self):
        from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer

        orch = self._dr_orch(SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False)))
        response = await orch.resolve(
            InvokeRequest(
                query="q",
                namespace="demo",
                options={"mode": "deep-reasoning", "includeDebugInfo": True},
                profile={"userId": "u", "resourceRoles": [{"role": "data-analyst", "resourceUID": "demo"}]},
            )
        )
        assert response.result.synthesized_answer == "Answer from executed queries."
        assert response.result.query_used is None
        assert response.result.sparql_generated is None

    @pytest.mark.asyncio
    async def test_deep_reasoning_rights_are_independent(self):
        """viewSource without viewOntology → SQL only. Catches the two Tier-3
        gates being swapped or collapsed (e.g. include_sparql=include_sql)."""
        orch = self._dr_orch(SQLFirewall(cedar_authorizer=self._source_only_authorizer()))
        response = await orch.resolve(
            InvokeRequest(
                query="q",
                namespace="demo",
                options={"mode": "deep-reasoning", "includeDebugInfo": True},
                profile={"userId": "u", "resourceRoles": [{"role": "custom", "resourceUID": "demo"}]},
            )
        )
        assert response.result.query_used == "SELECT revenue FROM t"
        assert response.result.sparql_generated is None


# ── Withheld identifiers are collected from the UNGATED artifacts ─────────

_RAW_TABLE = "sales_db.claims_ledger"
_RAW_IRI = "https://onto.example/kg/ClaimLedger"


def _role_profile(role: str) -> dict:
    return {"userId": "u", "resourceRoles": [{"role": role, "resourceUID": "demo"}]}


@pytest.mark.unit
class TestRawArtifactRedactionThroughRealPaths:
    """Through the real orchestrator + assembler with ``includeDebugInfo`` UNSET.

    The gated ``queryUsed`` / ``sparqlGenerated`` are blank for every caller here,
    so the scrub can only redact the table / slash-IRI because the assembler kept
    the ungated SQL/SPARQL privately. An owner (full visibility) is the positive
    control: the same values reach them untouched.
    """

    @staticmethod
    def _real_cedar(orch):
        from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer

        orch._firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
        return orch

    def _tier2_orch(self, *, ontop: bool):
        orch, parts = _make_orchestrator(tier2_success=True, tier2_ontop_assembly=ontop, return_parts=True)
        parts["strategy_resolve"].return_value = StrategyResult(
            sql=f"SELECT id, src FROM {_RAW_TABLE}",
            rows=[{"id": "1", "src": _RAW_TABLE, "cls": _RAW_IRI}],
            columns=["id", "src", "cls"],
            confidence=0.8,
            strategy_name=StrategyOption.ONTOP if ontop else StrategyOption.NL_TO_SQL,
            trace_steps=[],
            ontop_assembly=ontop,
            sparql=f"SELECT ?x WHERE {{ ?x a <{_RAW_IRI}> }}" if ontop else "",
            row_count=1,
            truncated=False,
            retrieved_tables=[],
            expanded_tables=[],
            ontology_version="",
        )
        return self._real_cedar(orch), {"tierOverride": 2}

    def _tier1_orch(self):
        orch = _make_orchestrator(metric_found=True)
        orch._metric_resolver.match.return_value = MetricMatch(
            found=True,
            metric_name="revenue",
            sql_template=f"SELECT sum(amount) AS total, max(src) AS src FROM {_RAW_TABLE}",
            columns=["total", "src"],
            data_source_id="ds-orders",
        )
        orch._query_executor.execute.return_value = QueryResult(
            rows=[{"total": 42000, "src": _RAW_TABLE.upper()}], columns=["total", "src"], row_count=1, truncated=False
        )
        return self._real_cedar(orch), {}

    def _deep_reasoning_orch(self):
        orch = _make_orchestrator()
        orch._agentic_retriever = AsyncMock()
        orch._agentic_retriever.resolve.return_value = Tier3Result(
            synthesized_answer=f"Revenue comes from {_RAW_TABLE} via {_RAW_IRI}.",
            supporting_content=(),
            graph_context=(),
            confidence=0.7,
            trace_steps=(),
            query_used=f"SELECT revenue FROM {_RAW_TABLE}",
            sparql_generated=f"SELECT ?r WHERE {{ ?x a <{_RAW_IRI}> }}",
        )
        return self._real_cedar(orch), {"mode": "deep-reasoning"}

    def _build(self, path: str):
        if path == "tier1":
            return self._tier1_orch()
        if path == "tier2-vkg":
            return self._tier2_orch(ontop=True)
        if path == "tier2-nl-to-sql":
            return self._tier2_orch(ontop=False)
        return self._deep_reasoning_orch()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["tier1", "tier2-vkg", "tier2-nl-to-sql", "deep-reasoning"])
    @pytest.mark.parametrize(("role", "blind"), [("data-analyst", True), ("namespace-owner", False)])
    async def test_table_and_slash_iri_redacted_for_blind_caller(self, path, role, blind):
        import json

        from coa_serve.schema_visibility import scrub_query_result

        orch, options = self._build(path)
        profile = _role_profile(role)
        response = await orch.resolve(InvokeRequest(query="q", namespace="demo", options=options, profile=profile))
        # includeDebugInfo unset: the gated artifacts are blank for every caller.
        assert response.result.query_used is None and response.result.sparql_generated is None

        vis = orch.schema_visibility("demo", profile)
        assert vis.full is (not blind)
        scrub_query_result(response.result, vis)
        dumped = json.dumps(response.model_dump(by_alias=True, exclude_none=True, mode="json")).lower()

        expected_present = not blind
        assert (_RAW_TABLE in dumped) is expected_present
        if path in ("tier2-vkg", "deep-reasoning"):  # the paths that generate SPARQL
            assert (_RAW_IRI.lower() in dumped) is expected_present
        # The answer/rows themselves are still delivered.
        if path == "deep-reasoning":
            assert response.result.synthesized_answer.startswith("Revenue comes from")
        else:
            assert response.result.result_rows


@pytest.mark.unit
class TestNlToSqlArtifactGate:
    """The non-Ontop Tier-2 assembly (``assemble_nl_to_sql``) under gating B."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("role", "sees_sql"), [("namespace-owner", True), ("data-analyst", False)])
    async def test_sql_gated_on_view_source(self, role, sees_sql):
        from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer

        orch = _make_orchestrator(tier2_success=True, tier2_ontop_assembly=False)
        orch._firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
        response = await orch.resolve(
            InvokeRequest(
                query="Show all claims",
                namespace="demo",
                options={"tierOverride": 2, "includeDebugInfo": True},
                profile=_role_profile(role),
            )
        )
        assert response.result.tier == 2
        assert response.result.result_rows == [{"id": "1"}]
        assert response.result.query_used == ("SELECT id FROM claims" if sees_sql else None)
        assert response.result.sparql_generated is None  # the NL->SQL path has no SPARQL


@pytest.mark.unit
class TestRequestVisibilityReused:
    """The entrypoint's resolved visibility is reused: no second Cedar evaluation."""

    class _ExplodingAuthorizer:
        def authorize(self, **kwargs):
            from coa_serve.tier2.cedar_authorizer import CedarDecision

            return CedarDecision(allowed=True)

        def can_view_source(self, **kwargs):
            raise AssertionError("Cedar re-evaluated viewSource")

        def can_view_ontology(self, **kwargs):
            raise AssertionError("Cedar re-evaluated viewOntology")

    def test_scope_decision_used_without_cedar(self):
        from coa_serve.schema_visibility import FULL_VISIBILITY, NO_VISIBILITY, schema_visibility_scope

        orch = _make_orchestrator()
        orch._firewall = SQLFirewall(cedar_authorizer=self._ExplodingAuthorizer())
        opts = {"includeDebugInfo": True}
        with schema_visibility_scope("demo", FULL_VISIBILITY):
            assert orch._resolve_include_sql(opts, "demo", {}) is True
            assert orch._resolve_include_sparql(opts, "demo", {}) is True
        with schema_visibility_scope("demo", NO_VISIBILITY):
            assert orch._resolve_include_sql(opts, "demo", {}) is False
            assert orch._resolve_include_sparql(opts, "demo", {}) is False

    def test_other_namespace_falls_back_to_fail_closed_probe(self):
        from coa_serve.schema_visibility import FULL_VISIBILITY, schema_visibility_scope

        orch = _make_orchestrator()
        orch._firewall = SQLFirewall(cedar_authorizer=self._ExplodingAuthorizer())
        with schema_visibility_scope("other-ns", FULL_VISIBILITY):
            # The probe raises → the firewall withholds; the other namespace's decision is not borrowed.
            assert orch._resolve_include_sql({"includeDebugInfo": True}, "demo", {}) is False
            assert orch._resolve_include_sparql({"includeDebugInfo": True}, "demo", {}) is False
