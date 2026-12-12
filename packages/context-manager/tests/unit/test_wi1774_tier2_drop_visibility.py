# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier-2 low-confidence drop visibility (#1774).

A Tier-2 result below the confidence threshold is still dropped, but the caller
now sees it (``fallback``, ``fallbackReason``, ``droppedResult``), the trace says
in plain language what happened, and the logs name the real reason.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog
from coa_common.constants import StructuredBackend
from coa_serve.config import load_config
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import _DROP_SCOPE
from coa_serve.schema_visibility import (
    NO_VISIBILITY,
    SchemaVisibility,
    schema_visibility_scope,
    scrub_query_result,
)
from coa_serve.sse_emitter import SSEEmitter
from coa_serve.step_ids import StepId
from coa_serve.tier2.strategy import (
    EMPTY_RESULT_CONFIDENCE_FLOOR,
    StrategyContext,
    StrategyOption,
    StrategyResult,
    StructuredQueryTier,
)
from coa_serve.trace import TraceCollector

from .test_orchestrator import _make_orchestrator
from .test_orchestrator_routing import (
    _COMPOUND_STRUCTURED_KNOWLEDGE,
    _build,
    _composition,
    _FakeMetricResolver,
    _request,
    _RoutingLLM,
    _tier3_result,
)

pytestmark = pytest.mark.unit

_STRUCTURED_VERDICT = '{"tiers": ["structured"], "operation": "lookup"}'
_FIVE_ROWS = [{"id": str(i)} for i in range(1, 6)]
_DROP_FIELDS = ("fallback", "fallbackReason", "droppedResult")


def _result(
    *, rows: list[dict], confidence: float, strategy: str = StrategyOption.ONTOP, sql: str | None = None
) -> StrategyResult:
    sparql = (
        "SELECT ?x WHERE { ?x a :Claim }" if strategy in (StrategyOption.ONTOP, StrategyOption.NL_TO_SPARQL) else ""
    )
    if sql is None:
        sql = "" if strategy == StrategyOption.NL_TO_SPARQL else "SELECT id FROM claims"
    return StrategyResult(
        sql=sql,
        rows=rows,
        columns=["id"],
        confidence=confidence,
        strategy_name=strategy,
        trace_steps=[],
        ontop_assembly=strategy == StrategyOption.ONTOP,
        sparql=sparql,
        row_count=len(rows),
        truncated=False,
        retrieved_tables=[],
        expanded_tables=[],
        ontology_version="",
    )


def _strategy(name: str, result: StrategyResult | None = None, *, side_effect=None) -> MagicMock:
    strategy = MagicMock()
    strategy.name = name
    strategy.supported_backends = frozenset({StructuredBackend.SQL})
    strategy.resolve = AsyncMock(return_value=result, side_effect=side_effect)
    return strategy


def _cascade(*strategies: MagicMock, floor: float | None = None):
    orch = _make_orchestrator()
    orch._structured_query_tier = StructuredQueryTier(strategies=list(strategies))
    if floor is not None:
        orch._tier2_confidence_floor = floor
    return orch


def _ask(query: str = "Show all claims", **options) -> InvokeRequest:
    return InvokeRequest(query=query, namespace="demo", options=options)


def _steps(trace: TraceCollector, step_id: str) -> list:
    return [s for s in trace.steps if s.step == step_id]


def _events(logs: list[dict], name: str) -> list[dict]:
    return [entry for entry in logs if entry.get("event") == name]


def _failure_reasons(logs: list[dict]) -> list[str]:
    return [entry["failure_reason"] for entry in _events(logs, "tier2_fallback_decision")]


def _wire(result) -> dict:
    return result.model_dump(by_alias=True, exclude_none=True, mode="json")


@pytest.mark.asyncio
@pytest.mark.parametrize("confidence", [0.0, 0.29])
async def test_cascade_drop_carries_the_fallback_fields(confidence):
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=confidence)))
    response = await orch.resolve(_ask())
    wire = _wire(response.result)
    assert response.result.tier == 3
    assert wire["fallback"] is True
    assert wire["fallbackReason"] == "tier2_low_confidence"
    assert wire["droppedResult"] == {
        "tier": 2,
        "strategy": "ontop",
        "confidence": confidence,
        "threshold": 0.3,
        "rowCount": 5,
        "truncated": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("confidence", [0.3, 0.9])
async def test_no_drop_leaves_the_fields_out(confidence):
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=confidence)))
    wire = _wire((await orch.resolve(_ask())).result)
    assert not set(_DROP_FIELDS) & set(wire)


@pytest.mark.asyncio
async def test_routed_drop_answered_by_deep_reasoning_carries_the_fields():
    env = _build(verdict=_STRUCTURED_VERDICT, strategy_result=_result(rows=_FIVE_ROWS, confidence=0.15))
    env.deep_strategy.resolve = AsyncMock(return_value=None)
    trace = TraceCollector()
    response = await env.orch.resolve(_request(), trace=trace)
    assert response.result.execution_mode == "deep-reasoning"
    assert response.result.fallback is True
    assert response.result.dropped_result.strategy == "ontop"
    assert response.result.dropped_result.confidence == 0.15
    (drop,) = _steps(trace, StepId.T2_DROPPED)
    assert drop.message.endswith(" The answer came from Deep Reasoning.")


@pytest.mark.asyncio
async def test_routed_writer_drop_answered_by_the_agent_carries_the_writer_drop():
    env = _build(verdict=_STRUCTURED_VERDICT, strategy_result=_result(rows=_FIVE_ROWS, confidence=0.0))
    env.deep_strategy.resolve = AsyncMock(
        return_value=_result(rows=[{"id": "9"}], confidence=0.6, strategy=StrategyOption.DEEP_REASONING)
    )
    trace = TraceCollector()
    response = await env.orch.resolve(_request(), trace=trace)
    assert response.result.tier == 2
    assert response.result.result_rows == [{"id": "9"}]
    assert response.result.fallback is True
    assert response.result.dropped_result.strategy == "ontop"
    assert response.result.dropped_result.row_count == 5
    (drop,) = _steps(trace, StepId.T2_DROPPED)
    assert drop.message.endswith(" The answer came from the Tier-2 SQL agent.")


@pytest.mark.asyncio
async def test_writer_and_agent_both_dropped_report_the_last_drop_and_trace_both():
    env = _build(verdict=_STRUCTURED_VERDICT, strategy_result=_result(rows=_FIVE_ROWS, confidence=0.1))
    env.deep_strategy.resolve = AsyncMock(
        return_value=_result(rows=[{"id": "9"}], confidence=0.2, strategy=StrategyOption.DEEP_REASONING)
    )
    trace = TraceCollector()
    response = await env.orch.resolve(_request(), trace=trace)
    assert response.result.execution_mode == "deep-reasoning"
    assert response.result.dropped_result.strategy == "deep-reasoning"
    assert response.result.dropped_result.confidence == 0.2
    drops = _steps(trace, StepId.T2_DROPPED)
    assert [d.detail["strategy"] for d in drops] == ["ontop", "deep-reasoning"]
    assert all(d.message.endswith(" The answer came from Deep Reasoning.") for d in drops)


@pytest.mark.asyncio
async def test_confidence_at_the_threshold_is_accepted_without_fields():
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.3)))
    trace = TraceCollector()
    response = await orch.resolve(_ask(), trace=trace)
    assert response.result.tier == 2
    assert response.result.fallback is None
    assert not _steps(trace, StepId.T2_DROPPED)


@pytest.mark.asyncio
async def test_pinned_tier2_returns_a_low_confidence_result_without_fields():
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.1)))
    trace = TraceCollector()
    response = await orch.resolve(_ask(tierOverride=2), trace=trace)
    assert response.result.tier == 2
    assert response.result.fallback is None
    assert response.result.dropped_result is None
    assert not _steps(trace, StepId.T2_DROPPED)


@pytest.mark.asyncio
async def test_a_capped_then_dropped_result_reports_the_capped_count():
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.1)))
    trace = TraceCollector()
    response = await orch.resolve(_ask(maxResults=3), trace=trace)
    assert response.result.dropped_result.row_count == 3
    assert response.result.dropped_result.truncated is True
    (drop,) = _steps(trace, StepId.T2_DROPPED)
    assert drop.detail["rowCount"] == 3
    assert drop.detail["truncated"] is True


_SQL = "SELECT id FROM claims"
_SPARQL = "SELECT ?x WHERE { ?x a :Claim }"


async def _dropped_with(strategy: str, vis: SchemaVisibility | None, *, opt_in: bool = True, profile=None):
    orch = _cascade(_strategy(strategy, _result(rows=_FIVE_ROWS, confidence=0.1, strategy=strategy)))
    request = InvokeRequest(
        query="Show all claims",
        namespace="demo",
        profile=profile or {},
        options={"includeDebugInfo": True} if opt_in else {},
    )
    if vis is None:
        response = await orch.resolve(request)
    else:
        with schema_visibility_scope("demo", vis):
            response = await orch.resolve(request)
            scrub_query_result(response.result, vis)
    return response.result.dropped_result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strategy", "vis", "sql", "sparql"),
    [
        (StrategyOption.NL_TO_SQL, SchemaVisibility(source=True, ontology=True), _SQL, None),
        (StrategyOption.NL_TO_SQL, SchemaVisibility(source=False, ontology=True), None, None),
        (StrategyOption.NL_TO_SPARQL, SchemaVisibility(source=True, ontology=True), None, _SPARQL),
        (StrategyOption.NL_TO_SPARQL, SchemaVisibility(source=True, ontology=False), None, None),
        (StrategyOption.ONTOP, SchemaVisibility(source=True, ontology=True), _SQL, _SPARQL),
        (StrategyOption.ONTOP, SchemaVisibility(source=True, ontology=False), _SQL, None),
        (StrategyOption.ONTOP, SchemaVisibility(source=False, ontology=True), None, _SPARQL),
        (StrategyOption.ONTOP, NO_VISIBILITY, None, None),
    ],
)
async def test_dropped_query_text_follows_each_engines_gate(strategy, vis, sql, sparql):
    dropped = await _dropped_with(strategy, vis)
    assert dropped.query_used == sql
    assert dropped.sparql_generated == sparql


@pytest.mark.asyncio
async def test_dropped_query_text_needs_the_opt_in():
    dropped = await _dropped_with(StrategyOption.ONTOP, SchemaVisibility(source=True, ontology=True), opt_in=False)
    assert dropped.query_used is None
    assert dropped.sparql_generated is None


@pytest.mark.asyncio
async def test_a_data_analyst_gets_the_drop_without_query_text():
    analyst = {"userId": "analyst-1", "resourceRoles": [{"role": "data-analyst", "resourceUID": "demo"}]}
    dropped = await _dropped_with(StrategyOption.ONTOP, None, profile=analyst)
    assert dropped is not None
    assert dropped.row_count == 5
    assert dropped.query_used is None
    assert dropped.sparql_generated is None


@pytest.mark.asyncio
async def test_rest_and_sse_done_carry_the_same_fields():
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.1)))
    response = await orch.resolve(_ask())
    rest = response.model_dump(by_alias=True, exclude_none=True, mode="json")["result"]
    done = SSEEmitter(request_id="r-1").format_done(response.result)["payload"]["result"]
    for name in _DROP_FIELDS:
        assert rest[name] == done[name]
    assert rest["fallback"] is True
    drop_steps = [s for s in done["trace"] if s["step"] == StepId.T2_DROPPED]
    assert drop_steps[0]["message"].endswith(" The answer came from Tier 3.")


@pytest.mark.asyncio
async def test_a_gate_drop_records_one_step_with_a_plain_message():
    orch = _cascade(
        _strategy(StrategyOption.NL_TO_SQL, _result(rows=_FIVE_ROWS, confidence=0.15, strategy="nl_to_sql"))
    )
    trace = TraceCollector()
    await orch.resolve(_ask(), trace=trace)
    (drop,) = _steps(trace, StepId.T2_DROPPED)
    assert drop.status == "skipped"
    assert drop.detail == {
        "strategy": "nl_to_sql",
        "confidence": 0.15,
        "threshold": 0.3,
        "rowCount": 5,
        "truncated": False,
    }
    assert drop.message == (
        "Tier 2 (NL→SQL) found 5 rows, but its confidence (0.15) is below the 0.3 threshold, "
        "so they were not used. The answer came from Tier 3."
    )


@pytest.mark.asyncio
async def test_the_message_survives_the_schema_scrub_and_names_no_schema():
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.1)))
    response = await orch.resolve(_ask())
    scrub_query_result(response.result, NO_VISIBILITY)
    (drop,) = [s for s in response.result.trace if s.step == StepId.T2_DROPPED]
    assert drop.detail is None
    assert drop.message.startswith("Tier 2 (Ontop) found 5 rows")
    assert "claims" not in drop.message and "Claim" not in drop.message


@pytest.mark.asyncio
async def test_an_in_chain_rejection_keeps_its_step_and_gains_a_message():
    orch = _cascade(
        _strategy(StrategyOption.NL_TO_SQL, _result(rows=[], confidence=0.1, strategy="nl_to_sql")),
        _strategy(StrategyOption.ONTOP, _result(rows=[], confidence=0.2)),
    )
    trace = TraceCollector()
    response = await orch.resolve(_ask(), trace=trace)
    assert response.result.tier == 3
    assert response.result.fallback is None
    (sql_step,) = _steps(trace, "t2.sql.failed")
    (vkg_step,) = _steps(trace, "t2.vkg.failed")
    assert sql_step.status == vkg_step.status == "failed"
    assert sql_step.message == "NL→SQL returned no rows at confidence 0.1 (below 0.3), so this result was set aside."
    assert vkg_step.message == "Ontop returned no rows at confidence 0.2 (below 0.3), so this result was set aside."
    assert not _steps(trace, StepId.T2_DROPPED)


def _deferring_chain(*, sparql_result: StrategyResult | None = None):
    # NL→SPARQL in the chain makes a low-confidence result with rows defer.
    return (
        _strategy(StrategyOption.NL_TO_SQL, _result(rows=_FIVE_ROWS, confidence=0.2, strategy="nl_to_sql")),
        _strategy(StrategyOption.NL_TO_SPARQL, sparql_result),
    )


@pytest.mark.asyncio
async def test_a_deferred_then_dropped_result_has_a_deferral_step_and_one_drop_step():
    orch = _cascade(*_deferring_chain())
    trace = TraceCollector()
    response = await orch.resolve(_ask(), trace=trace)
    assert response.result.tier == 3
    assert response.result.fallback is True
    (deferral,) = _steps(trace, "t2.sql.failed")
    assert deferral.status == "deferred"
    assert deferral.message == (
        "NL→SQL returned 5 rows at confidence 0.2 (below 0.3); "
        "kept as a fallback in case no other Tier-2 engine answers."
    )
    (drop,) = _steps(trace, StepId.T2_DROPPED)
    assert drop.message.endswith(" The answer came from Tier 3.")


@pytest.mark.asyncio
async def test_a_pinned_deferred_result_is_returned_and_its_message_claims_no_drop():
    orch = _cascade(*_deferring_chain())
    trace = TraceCollector()
    response = await orch.resolve(_ask(tierOverride=2), trace=trace)
    assert response.result.tier == 2
    assert response.result.fallback is None
    (deferral,) = _steps(trace, "t2.sql.failed")
    assert deferral.status == "deferred"
    assert "not used" not in deferral.message and "dropped" not in deferral.message
    assert not _steps(trace, StepId.T2_DROPPED)


@pytest.mark.asyncio
async def test_the_parallel_path_records_a_rejected_candidate_even_when_another_wins():
    orch = _cascade(
        _strategy(StrategyOption.NL_TO_SQL, _result(rows=[], confidence=0.1, strategy="nl_to_sql")),
        _strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.9)),
    )
    trace = TraceCollector()
    response = await orch.resolve(_ask(strategy="best"), trace=trace)
    assert response.result.tier == 2
    (rejected,) = _steps(trace, "t2.sql.failed")
    assert rejected.status == "failed"
    assert rejected.detail["reason"] == "empty_low_confidence"
    assert rejected.message == "NL→SQL returned no rows at confidence 0.1 (below 0.3), so this result was set aside."


@pytest.mark.asyncio
async def test_an_error_after_a_drop_carries_no_fields_and_the_message_says_so():
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.1)))
    orch._knowledge_retriever.resolve.side_effect = RuntimeError("tier 3 down")
    trace = TraceCollector()
    with pytest.raises(RuntimeError):
        await orch.resolve(_ask(), trace=trace)
    (drop,) = _steps(trace, StepId.T2_DROPPED)
    assert drop.message.endswith(" The request then ended with an error.")


@pytest.mark.asyncio
async def test_concurrent_requests_keep_their_own_drops():
    # Both requests are inside resolve() before either returns, and the drop is
    # recorded while the other request is still in flight.
    both_inside = asyncio.Barrier(2)
    drop_finished = asyncio.Event()

    async def resolve(query, namespace, context):
        await both_inside.wait()
        if query == "drop me":
            return _result(rows=_FIVE_ROWS, confidence=0.1)
        await drop_finished.wait()
        return _result(rows=_FIVE_ROWS, confidence=0.9)

    orch = _cascade(_strategy(StrategyOption.ONTOP, side_effect=resolve))

    async def ask_drop():
        response = await orch.resolve(_ask("drop me"))
        drop_finished.set()
        return response

    dropped, kept = await asyncio.gather(ask_drop(), orch.resolve(_ask("keep me")))

    assert _wire(dropped.result)["fallback"] is True
    assert not any(field in _wire(kept.result) for field in _DROP_FIELDS)
    assert kept.result.tier == 2
    assert not [s for s in kept.result.trace if s.step == StepId.T2_DROPPED]


@pytest.mark.asyncio
async def test_the_drop_scope_is_unset_after_a_request_raises():
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.1)))
    orch._knowledge_retriever.resolve.side_effect = RuntimeError("tier 3 down")
    with pytest.raises(RuntimeError):
        await orch.resolve(_ask())
    assert _DROP_SCOPE.get() is None


@pytest.mark.asyncio
async def test_the_drop_scope_is_unset_after_a_request_is_cancelled():
    inside = asyncio.Event()

    async def resolve(query, namespace, context):
        inside.set()
        await asyncio.Event().wait()

    orch = _cascade(_strategy(StrategyOption.ONTOP, side_effect=resolve))

    async def ask_and_report_scope():
        try:
            await orch.resolve(_ask())
        except asyncio.CancelledError:
            return _DROP_SCOPE.get()
        raise AssertionError("resolve() was not cancelled")

    task = asyncio.create_task(ask_and_report_scope())
    await inside.wait()
    task.cancel()
    assert await task is None


@pytest.mark.asyncio
async def test_a_compound_part_drop_is_traced_and_logged_but_not_surfaced():
    classifier = _RoutingLLM(
        default=_COMPOUND_STRUCTURED_KNOWLEDGE,
        by_question={"revenue": _STRUCTURED_VERDICT, "policy": '{"tiers": ["knowledge"], "operation": "lookup"}'},
    )
    env = _build(
        classifier_llm=classifier,
        composition=_composition(structured=True, unstructured=True),
        strategy_result=_result(rows=_FIVE_ROWS, confidence=0.1),
        knowledge_result=_tier3_result(answer="Travel is reimbursed.", passages=True),
    )
    env.deep_strategy.resolve = AsyncMock(return_value=None)
    trace = TraceCollector()
    with structlog.testing.capture_logs() as logs:
        response = await env.orch.resolve(_request("net revenue and travel policy?"), trace=trace)
    assert response.result.tier == 0
    assert response.result.fallback is None
    assert response.result.dropped_result is None
    (drop,) = _steps(trace, StepId.T2_DROPPED)
    assert drop.message.endswith(" The answer came from no structured answer for this part.")
    assert len(_events(logs, "tier2_dropped_low_confidence")) == 1


@pytest.mark.asyncio
async def test_a_drop_in_the_execution_error_fallback_is_traced_but_not_surfaced():
    # Tier 1 raises; _run_one_tier then runs Tier 2, whose result is dropped.
    from coa_serve.tier1.metric_resolver import MetricMatch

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
        strategy_result=_result(rows=_FIVE_ROWS, confidence=0.1),
    )
    trace = TraceCollector()
    with structlog.testing.capture_logs() as logs:
        response = await env.orch.resolve(_request("what was revenue?"), trace=trace)
    assert response.result.fallback is None
    assert response.result.dropped_result is None
    drops = _steps(trace, StepId.T2_DROPPED)
    assert len(drops) == 1
    assert " The answer came from " in drops[0].message
    assert len(_events(logs, "tier2_dropped_low_confidence")) == 1


@pytest.mark.asyncio
async def test_log_rule_1_a_field_fallthrough_keeps_its_event_even_at_low_confidence():
    text = "NOT_ANSWERABLE_FIELD: no such measure"
    refusal = _result(rows=[{"answer": text}], confidence=0.1, strategy="nl_to_sql", sql=f"SELECT '{text}' AS answer")
    refusal.columns = ["answer"]
    orch = _cascade(_strategy(StrategyOption.NL_TO_SQL, refusal))
    with structlog.testing.capture_logs() as logs:
        response = await orch.resolve(_ask("Customer satisfaction score"))
    assert response.result.fallback is None
    assert len(_events(logs, "tier2_not_answerable_field_fallthrough")) == 1
    assert not _events(logs, "tier2_dropped_low_confidence")
    assert _failure_reasons(logs) == ["tier2_not_answerable_field"]


@pytest.mark.asyncio
async def test_log_rule_2_a_gate_drop_logs_its_event_and_reason():
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.15)))
    with structlog.testing.capture_logs() as logs:
        await orch.resolve(_ask())
    (event,) = _events(logs, "tier2_dropped_low_confidence")
    assert event["strategy"] == "ontop"
    assert event["confidence"] == 0.15
    assert event["threshold"] == 0.3
    assert event["row_count"] == 5
    assert event["truncated"] is False
    assert not _events(logs, "tier2_low_confidence_fallthrough")
    assert _failure_reasons(logs) == ["tier2_low_confidence"]


@pytest.mark.asyncio
async def test_log_rule_3_in_chain_low_confidence_rejections():
    orch = _cascade(
        _strategy(StrategyOption.NL_TO_SQL, _result(rows=[], confidence=0.1, strategy="nl_to_sql")),
        _strategy(StrategyOption.ONTOP, _result(rows=[], confidence=0.2)),
    )
    with structlog.testing.capture_logs() as logs:
        await orch.resolve(_ask())
    assert not _events(logs, "tier2_dropped_low_confidence")
    assert _failure_reasons(logs) == ["tier2_rejected_low_confidence"]


@pytest.mark.asyncio
async def test_log_rule_3_on_the_parallel_path():
    orch = _cascade(
        _strategy(StrategyOption.NL_TO_SQL, _result(rows=[], confidence=0.1, strategy="nl_to_sql")),
        _strategy(StrategyOption.ONTOP, None),
    )
    with structlog.testing.capture_logs() as logs:
        await orch.resolve(_ask(strategy="best"))
    assert _failure_reasons(logs) == ["tier2_rejected_low_confidence"]


@pytest.mark.asyncio
async def test_log_rule_4_real_failures_stay_all_strategies_failed():
    orch = _cascade(
        _strategy(StrategyOption.NL_TO_SQL, side_effect=RuntimeError("column error")),
        _strategy(StrategyOption.ONTOP, None),
    )
    with structlog.testing.capture_logs() as logs:
        await orch.resolve(_ask())
    assert _failure_reasons(logs) == ["all_strategies_failed"]


@pytest.mark.asyncio
async def test_log_a_rejection_then_a_gate_drop_is_a_gate_drop():
    orch = _cascade(
        _strategy(StrategyOption.NL_TO_SQL, _result(rows=[], confidence=0.1, strategy="nl_to_sql")),
        _strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.2)),
    )
    with structlog.testing.capture_logs() as logs:
        response = await orch.resolve(_ask())
    assert response.result.fallback is True
    assert _failure_reasons(logs) == ["tier2_low_confidence"]


class TestThresholdSetting:
    @staticmethod
    def _load(monkeypatch, value: str | None):
        monkeypatch.delenv("TIER2_CONFIDENCE_FLOOR", raising=False)
        if value is not None:
            monkeypatch.setenv("TIER2_CONFIDENCE_FLOOR", value)
        with patch("coa_serve.config.boto3") as mock_boto3:
            mock_ssm = MagicMock()
            mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
            mock_boto3.client.return_value = mock_ssm
            with structlog.testing.capture_logs() as logs:
                config = load_config()
        return config, logs

    def test_default_is_0_3_and_is_logged_after_the_routing_settings(self, monkeypatch):
        config, logs = self._load(monkeypatch, None)
        assert config.tier2_confidence_floor == 0.3
        (event,) = _events(logs, "tier2_confidence_floor_configured")
        assert event["value"] == 0.3
        names = [entry.get("event") for entry in logs]
        assert names.index("config_loaded") < names.index("tier2_confidence_floor_configured")

    @pytest.mark.parametrize("value", ["0.2", "0", "0.3"])
    def test_a_value_in_range_is_used(self, monkeypatch, value):
        config, logs = self._load(monkeypatch, value)
        assert config.tier2_confidence_floor == float(value)
        assert _events(logs, "tier2_confidence_floor_configured")[0]["value"] == float(value)

    @pytest.mark.parametrize("value", ["abc", "-0.1", "0.31", "1"])
    def test_a_bad_value_warns_and_uses_0_3(self, monkeypatch, value):
        config, logs = self._load(monkeypatch, value)
        assert config.tier2_confidence_floor == 0.3
        assert any(e.get("name") == "TIER2_CONFIDENCE_FLOOR" and e.get("log_level") == "warning" for e in logs)


@pytest.mark.asyncio
async def test_a_lower_threshold_keeps_a_result_the_default_drops():
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.25)), floor=0.2)
    trace = TraceCollector()
    response = await orch.resolve(_ask(), trace=trace)
    assert response.result.tier == 2
    assert response.result.fallback is None
    assert not _steps(trace, StepId.T2_DROPPED)


@pytest.mark.asyncio
async def test_a_lower_threshold_reaches_the_chain_rejection_and_deferral():
    # At 0.2 an empty result at 0.25 is a confident empty, and a 0.25 result with
    # rows is not deferred, so no contradictory low-confidence step is recorded.
    empty = _cascade(
        _strategy(StrategyOption.NL_TO_SQL, _result(rows=[], confidence=0.25, strategy="nl_to_sql")), floor=0.2
    )
    trace = TraceCollector()
    response = await empty.resolve(_ask(), trace=trace)
    assert response.result.tier == 2
    assert not _steps(trace, "t2.sql.failed")

    deferring = _cascade(
        _strategy(StrategyOption.NL_TO_SQL, _result(rows=_FIVE_ROWS, confidence=0.25, strategy="nl_to_sql")),
        _strategy(StrategyOption.NL_TO_SPARQL, None),
        floor=0.2,
    )
    trace = TraceCollector()
    response = await deferring.resolve(_ask(), trace=trace)
    assert response.result.tier == 2
    assert not _steps(trace, "t2.sql.failed")
    deferring._structured_query_tier._strategies[1].resolve.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_lower_threshold_is_reported_in_the_drop():
    orch = _cascade(_strategy(StrategyOption.ONTOP, _result(rows=_FIVE_ROWS, confidence=0.1)), floor=0.2)
    response = await orch.resolve(_ask())
    assert response.result.dropped_result.threshold == 0.2


@pytest.mark.asyncio
async def test_a_chain_outside_run_tier2_keeps_0_3():
    # The deep-reasoning structured tool builds its own StrategyContext, which keeps
    # the fixed floor whatever TIER2_CONFIDENCE_FLOOR says.
    assert StrategyContext().confidence_floor == EMPTY_RESULT_CONFIDENCE_FLOOR == 0.3
    tier = StructuredQueryTier(
        strategies=[_strategy(StrategyOption.NL_TO_SQL, _result(rows=[], confidence=0.25, strategy="nl_to_sql"))]
    )
    assert await tier.resolve("q", "demo", StrategyContext()) is None


def test_minority_vote_and_agentic_clamp_stay_at_0_3():
    from coa_serve.tier2.nl_to_sql.agentic_strategy import _reported_confidence
    from coa_serve.tier2.nl_to_sql.strategy import _vote_confidence

    assert _vote_confidence(1, 3) == 0.3
    assert _reported_confidence(0.0) == 0.3
