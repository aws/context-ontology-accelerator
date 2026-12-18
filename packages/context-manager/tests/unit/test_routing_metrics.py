# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Routing metrics: what each routed request emits, with bounded dimensions."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path

import pytest
import structlog
from coa_serve import routing_metrics
from coa_serve.deadline import Deadline
from coa_serve.exceptions import QueryRejectedError
from coa_serve.router.task import SubQuestion, TaskPlan

from tests.unit import test_orchestrator_routing as routing


@pytest.fixture
def emitted(monkeypatch):
    """Every metric the routing helpers emit, as (name, value, unit, dimensions)."""
    calls: list[tuple[str, float, str, dict]] = []

    def fake(namespace, name, value, unit="None", *, rollup=False, **dims):  # noqa: ARG001
        assert namespace == "COA/Serve"
        calls.append((name, value, unit, dims))

    monkeypatch.setattr(routing_metrics, "emit_metric", fake)
    return calls


def _named(calls, name):
    return [c for c in calls if c[0] == name]


@pytest.mark.unit
class TestHelpers:
    def test_routed_request_dimensions(self, emitted):
        routing_metrics.record_routed("single_tier", "structured", part=False, fast_path=True)
        assert _named(emitted, "RoutedRequests") == [
            ("RoutedRequests", 1, "Count", {"PlanType": "single_tier", "Outcome": "structured", "Scope": "request"})
        ]
        assert _named(emitted, "FastPathRequests")[0][3] == {"Scope": "request"}

    def test_error_kind_is_not_a_dimension_and_an_unknown_label_is_bounded(self, emitted):
        routing_metrics.record_routed(
            "single_tier", "execution-error-fallback:DataSourceUnavailableError", part=True, fast_path=False
        )
        routing_metrics.record_routed("agentic", "something-new", part=False, fast_path=False)
        routed = _named(emitted, "RoutedRequests")
        assert routed[0][3]["Outcome"] == "execution-error-fallback" and routed[0][3]["Scope"] == "part"
        assert routed[1][3]["Outcome"] == "other"
        assert len(_named(emitted, "ExecutionErrorFallbacks")) == 1
        assert all("DataSourceUnavailableError" not in json.dumps(c[3]) for c in emitted)

    def test_empty_answer_fallback_counts_a_deep_reasoning_escalation(self, emitted):
        routing_metrics.record_routed("single_tier", "empty-answer-fallback", part=False, fast_path=False)
        assert len(_named(emitted, "DeepReasoningEscalations")) == 1

    def test_emission_errors_never_reach_the_caller(self, monkeypatch, capsys):
        # The real emitter writes EMF to stdout and swallows its own errors.
        monkeypatch.setattr("coa_common.metrics.json.dumps", lambda *_a, **_k: (_ for _ in ()).throw(ValueError()))
        routing_metrics.record_routed("single_tier", "metric", part=False, fast_path=False)
        assert capsys.readouterr().out == ""

    def test_the_real_emitter_writes_emf(self, capsys):
        routing_metrics.record_latency("compound", route_ms=12.5, total_ms=900.0, part=False)
        docs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        latency = next(d for d in docs if "RouteLatency" in d)
        assert latency["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "COA/Serve"
        assert latency["RouteLatency"] == 12.5 and latency["PlanType"] == "compound"


@pytest.mark.unit
class TestOrchestratorEmission:
    async def test_a_routed_single_tier_request(self, emitted):
        env = routing._build(
            verdict='{"tiers": ["structured"], "operation": "lookup"}',
            strategy_result=routing._strategy_result(rows=[{"id": "1"}], confidence=0.85),
        )
        await env.orch.resolve(routing._request())
        routed = _named(emitted, "RoutedRequests")
        assert [c[3] for c in routed] == [{"PlanType": "single_tier", "Outcome": "structured", "Scope": "request"}]
        assert {c[0] for c in emitted} >= {"ClassifierLatency", "RouteLatency", "RoutedRequestLatency"}
        assert _named(emitted, "RouteLatency")[0][3] == {"PlanType": "single_tier", "Scope": "request"}

    async def test_a_pinned_request_counts_as_pinned_and_not_routed(self, emitted):
        env = routing._build(
            verdict='{"tiers": ["structured"]}',
            strategy_result=routing._strategy_result(rows=[{"id": "1"}], confidence=0.85),
        )
        await env.orch.resolve(routing._request(options={"tierOverride": 2}))
        assert len(_named(emitted, "PinnedRequests")) == 1
        assert _named(emitted, "RoutedRequests") == []

    async def test_a_compound_plan_counts_its_parts_and_each_part(self, emitted):
        classifier = routing._RoutingLLM(
            default=routing._COMPOUND_STRUCTURED_KNOWLEDGE,
            by_question={
                "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
                "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
            },
        )
        env = routing._build(
            classifier_llm=classifier,
            composition=routing._composition(structured=True, unstructured=True),
            strategy_result=routing._strategy_result(rows=[{"region": "West"}], confidence=0.85),
        )
        await env.orch.resolve(routing._request("net revenue and travel policy?"))
        assert _named(emitted, "PlanSize") == [("PlanSize", 2, "Count", {"PlanType": "compound"})]
        scopes = sorted(c[3]["Scope"] for c in _named(emitted, "RoutedRequests"))
        assert scopes == ["part", "part", "request"]
        for name in ("RouteLatency", "RoutedRequestLatency"):
            assert sorted(c[3]["Scope"] for c in _named(emitted, name)) == ["part", "part", "request"]
        # This verdict gives its parts no operation, so each part is classified
        # again, and those calls are counted as parts, not as requests.
        assert sorted(c[3]["Scope"] for c in _named(emitted, "ClassifierLatency")) == ["part", "part", "request"]

    async def test_a_task_plan_counts_its_steps_and_each_step_as_a_part(self, emitted):
        top = (
            '{"operation": "multi_step", "relation": "dependent", '
            '"parts": [{"text": "lowest region", "tiers": ["structured"]}, '
            '{"text": "its manager", "tiers": ["structured"]}]}'
        )
        classifier = routing._RoutingLLM(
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
        env = routing._build(
            classifier_llm=classifier,
            strategy_result=routing._strategy_result(rows=[{"region": "West"}], confidence=0.85),
            task_planner=routing._FakePlanner(plan),
            task_composer=routing._FakeComposer(),
        )
        await env.orch.resolve(routing._request("which region is lowest and who manages it?"))
        assert _named(emitted, "PlanSize") == [("PlanSize", 2, "Count", {"PlanType": "task"})]
        routed = _named(emitted, "RoutedRequests")
        assert sorted(c[3]["Scope"] for c in routed) == ["part", "part", "request"]
        assert [c[3]["PlanType"] for c in routed if c[3]["Scope"] == "request"] == ["task"]
        assert sorted(c[3]["Scope"] for c in _named(emitted, "RouteLatency")) == ["part", "part", "request"]
        # The steps are classified again (a task step has no parent verdict), as parts.
        assert sorted(c[3]["Scope"] for c in _named(emitted, "ClassifierLatency")) == ["part", "part", "request"]

    async def test_a_classifier_failure_is_counted(self, emitted):
        env = routing._build(verdict="not json at all")
        await env.orch.resolve(routing._request())
        assert [c[3] for c in _named(emitted, "ClassifierFailures")] == [{"Scope": "request"}]
        assert [c[3]["Outcome"] for c in _named(emitted, "RoutedRequests")] == ["router-error"]
        assert _named(emitted, "RouteLatency")[0][3] == {"PlanType": "none", "Scope": "request"}
        assert _named(emitted, "RoutedRequestLatency")[0][3] == {"PlanType": "none", "Scope": "request"}

    async def test_a_plan_that_raises_is_still_counted_and_timed(self, emitted, monkeypatch):
        env = routing._build(
            verdict='{"tiers": ["structured"], "operation": "lookup"}',
            strategy_result=routing._strategy_result(rows=[{"id": "1"}], confidence=0.85),
        )

        async def boom(*_a, **_k):
            raise RuntimeError("tier blew up")

        monkeypatch.setattr(env.orch, "_execute_plan", boom)
        with pytest.raises(RuntimeError, match="tier blew up"):
            await env.orch.resolve(routing._request())
        assert [c[3] for c in _named(emitted, "RoutedRequests")] == [
            {"PlanType": "single_tier", "Outcome": "exception", "Scope": "request"}
        ]
        assert _named(emitted, "RouteLatency")[0][3] == {"PlanType": "single_tier", "Scope": "request"}
        assert len(_named(emitted, "RoutedRequestLatency")) == 1

    async def test_a_cancelled_plan_is_counted_as_cancelled(self, emitted, monkeypatch):
        env = routing._build(
            verdict='{"tiers": ["structured"], "operation": "lookup"}',
            strategy_result=routing._strategy_result(rows=[{"id": "1"}], confidence=0.85),
        )

        async def cancelled(*_a, **_k):
            raise asyncio.CancelledError

        monkeypatch.setattr(env.orch, "_execute_plan", cancelled)
        with pytest.raises(asyncio.CancelledError):
            await env.orch.resolve(routing._request())
        assert [c[3]["Outcome"] for c in _named(emitted, "RoutedRequests")] == ["cancelled"]
        assert len(_named(emitted, "RoutedRequestLatency")) == 1

    async def test_a_denial_is_a_client_error_not_an_exception(self, emitted, monkeypatch):
        from coa_serve.exceptions import AccessDeniedError

        env = routing._build(
            verdict='{"tiers": ["structured"], "operation": "lookup"}',
            strategy_result=routing._strategy_result(rows=[{"id": "1"}], confidence=0.85),
        )

        async def denied(*_a, **_k):
            raise AccessDeniedError("no")

        monkeypatch.setattr(env.orch, "_execute_plan", denied)
        with pytest.raises(AccessDeniedError):
            await env.orch.resolve(routing._request())
        assert [c[3]["Outcome"] for c in _named(emitted, "RoutedRequests")] == ["client-error"]

    async def test_a_part_cut_off_at_the_deadline_leaves_its_routing_record(self, emitted, monkeypatch):
        classifier = routing._RoutingLLM(
            default=routing._COMPOUND_STRUCTURED_KNOWLEDGE,
            by_question={
                "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
                "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
            },
        )
        env = routing._build(
            classifier_llm=classifier,
            composition=routing._composition(structured=True, unstructured=True),
            strategy_result=routing._strategy_result(rows=[{"region": "West"}], confidence=0.85),
        )
        original = env.orch._execute_plan

        async def slow_parts(*args, **kwargs):
            if kwargs.get("part"):
                await asyncio.sleep(5)  # outlasts the request's deadline
            return await original(*args, **kwargs)

        monkeypatch.setattr(env.orch, "_execute_plan", slow_parts)
        await env.orch.resolve(routing._request("net revenue and travel policy?"), deadline=Deadline(budget_s=0.2))
        parts = [c[3] for c in _named(emitted, "RoutedRequests") if c[3]["Scope"] == "part"]
        assert [p["Outcome"] for p in parts] == ["cancelled", "cancelled"]
        # Routed records and latency records line up per part.
        part_latency = [c for c in _named(emitted, "RoutedRequestLatency") if c[3]["Scope"] == "part"]
        assert len(part_latency) == len(parts)

    @pytest.mark.parametrize("held", ["question", "parts"])
    async def test_a_part_cut_off_before_its_plan_leaves_its_routing_record(self, emitted, held):
        # Holding the question's classification spends the deadline before the parts
        # start (timeout 0); holding the parts' classifications cuts them off mid-routing.
        deadline = Deadline(budget_s=0.05)

        class _OutlastingClassifier(routing._RoutingLLM):
            async def converse(self, prompt, *, guard_content=None, **kw):
                if self.calls == 0 and held == "question":
                    while deadline.remaining_s() > 0:
                        await asyncio.sleep(0.01)
                elif self.calls > 0 and held == "parts":
                    await asyncio.Event().wait()
                return await super().converse(prompt, guard_content=guard_content, **kw)

        classifier = _OutlastingClassifier(
            default=routing._COMPOUND_STRUCTURED_KNOWLEDGE,
            by_question={
                "revenue": '{"tiers": ["structured"], "operation": "lookup"}',
                "policy": '{"tiers": ["knowledge"], "operation": "lookup"}',
            },
        )
        env = routing._build(
            classifier_llm=classifier,
            composition=routing._composition(structured=True, unstructured=True),
            strategy_result=routing._strategy_result(rows=[{"region": "West"}], confidence=0.85),
        )
        with structlog.testing.capture_logs() as logs:
            await env.orch.resolve(routing._request("net revenue and travel policy?"), deadline=deadline)
        parts = [c[3] for c in _named(emitted, "RoutedRequests") if c[3]["Scope"] == "part"]
        assert [(p["PlanType"], p["Outcome"]) for p in parts] == [("none", "cancelled"), ("none", "cancelled")]
        part_latency = [c[3] for c in _named(emitted, "RoutedRequestLatency") if c[3]["Scope"] == "part"]
        assert part_latency == [{"PlanType": "none", "Scope": "part"}] * 2
        cut = [r for r in routing._route_logs(logs) if r["outcome"] == "cancelled"]
        assert [(r["plan_type"], r["error_kind"]) for r in cut] == [(None, None), (None, None)]
        if held == "question":  # cut off in the namespace lookup, before routing started
            route_ms = [c[1] for c in _named(emitted, "RouteLatency") if c[3]["Scope"] == "part"]
            assert route_ms == [0.0, 0.0]

    async def test_a_request_cancelled_while_routing_leaves_one_request_record(self, emitted):
        started = asyncio.Event()

        class _HeldClassifier(routing._RoutingLLM):
            async def converse(self, prompt, *, guard_content=None, **kw):
                started.set()
                await asyncio.Event().wait()

        env = routing._build(
            classifier_llm=_HeldClassifier(),
            composition=routing._composition(structured=True, unstructured=True),
        )
        with structlog.testing.capture_logs() as logs:
            task = asyncio.ensure_future(env.orch.resolve(routing._request("net revenue and travel policy?")))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        routed = [c[3] for c in _named(emitted, "RoutedRequests")]
        assert routed == [{"PlanType": "none", "Outcome": "cancelled", "Scope": "request"}]
        latency = [c[3] for c in _named(emitted, "RoutedRequestLatency")]
        assert latency == [{"PlanType": "none", "Scope": "request"}]
        assert routing._route_log(logs)["outcome"] == "cancelled"

    async def test_a_request_the_preflight_rejects_leaves_its_routing_record(self, emitted):
        env = routing._build(verdict='{"tiers": ["structured"]}', system_preflight=routing._GibberishPreflight())
        with structlog.testing.capture_logs() as logs, pytest.raises(QueryRejectedError):
            await env.orch.resolve(routing._request())
        routed = [c[3] for c in _named(emitted, "RoutedRequests")]
        assert routed == [{"PlanType": "none", "Outcome": "client-error", "Scope": "request"}]
        assert [c[3] for c in _named(emitted, "RoutedRequestLatency")] == [{"PlanType": "none", "Scope": "request"}]
        log = routing._route_log(logs)
        assert (log["outcome"], log["error_kind"]) == ("client-error", "QueryRejectedError")

    async def test_a_request_whose_namespace_lookup_raises_leaves_its_routing_record(self, emitted):
        env = routing._build(verdict='{"tiers": ["structured"]}')

        async def broken(_namespace):
            raise RuntimeError("lookup down")

        env.orch._composition_for = broken
        with pytest.raises(RuntimeError):
            await env.orch.resolve(routing._request())
        routed = [c[3] for c in _named(emitted, "RoutedRequests")]
        assert routed == [{"PlanType": "none", "Outcome": "exception", "Scope": "request"}]
        latency = [c for c in _named(emitted, "RouteLatency")]
        assert [(c[1], c[3]) for c in latency] == [(0.0, {"PlanType": "none", "Scope": "request"})]


_ORCHESTRATOR = Path(routing_metrics.__file__).with_name("orchestrator.py")


def _bare_label(node: ast.AST) -> bool:
    if isinstance(node, ast.IfExp):
        return _bare_label(node.body) or _bare_label(node.orelse)
    return isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Constant) and isinstance(node.value, str))


@pytest.mark.unit
class TestOutcomeLabels:
    def test_every_label_is_reported_as_itself(self):
        for label in routing_metrics.OutcomeLabel:
            assert routing_metrics._outcome(label) == label.value
            assert routing_metrics._outcome(routing_metrics.with_kind(label, "SomeError")) == label.value

    def test_the_orchestrator_writes_no_bare_outcome_string(self):
        # Every outcome label comes from OutcomeLabel, so a new one cannot report as "other".
        tree = ast.parse(_ORCHESTRATOR.read_text())
        found = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.keyword)
                and node.arg == "outcome_label"
                or isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id in ("label", "outcome_label") for t in node.targets)
            ):
                candidate = node.value
            elif (
                isinstance(node, ast.Assign)
                and isinstance(node.targets[0], ast.Tuple)
                and isinstance(node.value, ast.Tuple)
                and len(node.targets[0].elts) == len(node.value.elts)
            ):
                # ``response, outcome_label = x, "label"``
                names = [t.id if isinstance(t, ast.Name) else None for t in node.targets[0].elts]
                if "outcome_label" not in names:
                    continue
                candidate = node.value.elts[names.index("outcome_label")]
            elif isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple) and len(node.value.elts) >= 2:
                candidate = node.value.elts[1]
            else:
                continue
            if _bare_label(candidate):
                found.append(candidate.lineno)
        assert found == [], f"bare outcome strings at orchestrator.py lines {found}"
