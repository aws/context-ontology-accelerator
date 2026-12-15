# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 1 for a traditional metric whose query is SPARQL: seeded as SPARQL, run on its graph source."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.neptune import DEFAULT_MAX_RESULTS
from coa_serve.exceptions import AccessDeniedError
from coa_serve.models import InvokeRequest
from coa_serve.step_ids import StepId
from coa_serve.tier1.metric_resolver import MetricMatch, MetricResolver
from coa_serve.tier1.metric_types import QUERY_LANGUAGE_SPARQL, QUERY_LANGUAGE_SQL
from coa_serve.tier2.sparql.strategy import MetricSparqlAnswer, MetricSparqlRefusal
from coa_serve.tier2.sql_firewall import FirewallResult

from .test_orchestrator import _make_orchestrator
from .test_sparql_strategy import _Harness, _source

pytestmark = pytest.mark.unit

ORDER_COUNT = "PREFIX ex: <http://example.org/shop#> SELECT (COUNT(?o) AS ?total) WHERE { ?o a ex:Order }"


def _row(dialects: list[dict], backend: str | None = None) -> dict:
    row = {
        "name": "order_count",
        "description": "Number of orders",
        "expressionDialects": json.dumps(dialects),
        "dataSourceId": "order-graph",
        "sourceTable": "",
        "namespace": "shop",
    }
    return {**row, "queryBackend": backend} if backend else row


SPARQL_ROW = [{"dialect": "", "expression": ORDER_COUNT}]


# ── Resolver ─────────────────────────────────────────────────────────────


class TestResolverSeed:
    def test_bindings_to_seed_sparql_backend_seeds_sparql_language(self) -> None:
        [seed] = MetricResolver()._bindings_to_seed([_row(SPARQL_ROW, "SPARQL")])
        assert seed["query_language"] == QUERY_LANGUAGE_SPARQL
        assert seed["sparql_query"] == ORDER_COUNT
        assert seed["sql_template"] == ""  # nothing on the SQL path ever reads the SPARQL

    def test_bindings_to_seed_without_backend_reads_as_sql(self) -> None:
        [seed] = MetricResolver()._bindings_to_seed([_row([{"dialect": "TRINO", "expression": "SELECT 1"}])])
        assert seed["query_language"] == QUERY_LANGUAGE_SQL
        assert seed["sparql_query"] == ""
        assert seed["sql_template"] == "SELECT 1"

    async def test_known_without_sparql_metrics_only_after_a_recent_read(self) -> None:
        neptune = AsyncMock()
        neptune.query.return_value = [_row([{"dialect": "TRINO", "expression": "SELECT 1"}])]
        resolver = MetricResolver(neptune_client=neptune)
        assert resolver.known_without_sparql_metrics("shop") is False  # nothing read yet: the match must run
        await resolver.start()
        assert resolver.known_without_sparql_metrics("shop") is False  # a miss would still read the namespace
        await resolver.match("no such metric", "shop")  # the on-miss read
        assert resolver.known_without_sparql_metrics("shop") is True
        neptune.query.return_value = [_row(SPARQL_ROW, "SPARQL")]
        resolver._namespace_read_at.clear()
        assert resolver.known_without_sparql_metrics("shop") is False  # stale: the match reads it again
        await resolver.match("no such metric", "shop")
        assert resolver.known_without_sparql_metrics("shop") is False

    async def test_match_sparql_metric_carries_language_and_query(self) -> None:
        neptune = AsyncMock()
        neptune.query.return_value = [_row(SPARQL_ROW, "SPARQL")]
        resolver = MetricResolver(neptune_client=neptune)
        await resolver.start()
        match = await resolver.match("order_count", "shop")
        assert match.found
        assert match.query_language == QUERY_LANGUAGE_SPARQL
        assert match.sparql_query == ORDER_COUNT
        assert match.sql_template == ""
        assert match.dimensions == []  # SPARQL braces are never read as {dim} placeholders


# ── Orchestrator ─────────────────────────────────────────────────────────


def _sparql_match() -> MetricMatch:
    return MetricMatch(
        found=True,
        metric_id="shop:order_count",
        metric_name="order_count",
        data_source_id="order-graph",
        query_language=QUERY_LANGUAGE_SPARQL,
        sparql_query=ORDER_COUNT,
    )


def _answer() -> MetricSparqlAnswer:
    return MetricSparqlAnswer(
        rows=[{"total": "42"}],
        columns=["total"],
        sparql=ORDER_COUNT + "\nLIMIT 10000",
        engine="neptune",
        data_source_id="order-graph",
        truncated=False,
        firewall_ms=1,
        execute_ms=5,
    )


def _orchestrator(runner: object | None):
    orch = _make_orchestrator(metric_found=False)
    orch._metric_resolver.match.return_value = _sparql_match()
    orch._metric_resolver.known_without_sparql_metrics = MagicMock(return_value=False)
    orch._sparql_metric_runner = runner
    return orch


def _runner(outcome: object) -> MagicMock:
    return MagicMock(run_metric_query=AsyncMock(return_value=outcome))


def _step(response, step_id: str, status: str | None = None):
    return next(s for s in response.result.trace if s.step == step_id and (status is None or s.status == status))


class TestOrchestratorSparqlMetric:
    async def test_tier1_sparql_metric_executes_through_runner_and_returns_value(self) -> None:
        runner = _runner(_answer())
        orch = _orchestrator(runner)
        orch._resolve_include_sparql = MagicMock(return_value=True)  # opted in and the caller may view the ontology
        response = await orch.resolve(
            InvokeRequest(query="order_count", namespace="shop", options={"includeDebugInfo": True})
        )
        assert response.result.tier == 1
        assert response.result.result_rows == [{"total": "42"}]
        # A SPARQL metric's query is a graph-schema artifact: shown as SPARQL, never as the SQL a caller may view.
        assert response.result.sparql_generated == ORDER_COUNT
        assert response.result.query_used is None
        assert response.result.metadata["columns"] == ["total"]
        call = runner.run_metric_query.call_args
        assert call.args == (ORDER_COUNT, "shop", "order-graph")
        assert call.kwargs["timeout_s"] == 35
        assert _step(response, StepId.T1_AUTHORIZE, "allow").detail["decision"] == "allow"
        execute = _step(response, StepId.T1_EXECUTE, "success")
        assert execute.detail["queryLanguage"] == "sparql"
        assert execute.detail["engine"] == "neptune" and execute.detail["rowCount"] == 1
        assert _step(response, StepId.T1_FIREWALL, "success").detail["queryLanguage"] == "sparql"
        orch._query_executor.execute.assert_not_awaited()  # the SQL engine never sees it

    async def test_tier1_sparql_metric_firewall_rejection_falls_through_with_reason(self) -> None:
        refusal = MetricSparqlRefusal("firewall", "sparql_firewall_rejected", {"rule": "F5_federated"})
        orch = _orchestrator(_runner(refusal))
        response = await orch.resolve(InvokeRequest(query="order_count", namespace="shop"))
        assert response.result.tier != 1
        step = _step(response, StepId.T1_FIREWALL, "error")
        assert step.detail == {"queryLanguage": "sparql", "reason": "sparql_firewall_rejected", "rule": "F5_federated"}

    async def test_tier1_sparql_metric_truncated_read_is_refused_not_answered_as_first_page(self) -> None:
        capped = replace(_answer(), truncated=True)
        orch = _orchestrator(_runner(capped))
        response = await orch.resolve(InvokeRequest(query="order_count", namespace="shop"))
        assert response.result.tier != 1
        step = _step(response, StepId.T1_EXECUTE, "error")
        assert step.detail["reason"] == "row_limit" and step.detail["queryLanguage"] == "sparql"
        assert not any(s.step == StepId.T1_EXECUTE and s.status == "success" for s in response.result.trace)

    async def test_tier1_sparql_metric_with_dimensions_declines(self) -> None:
        runner = _runner(_answer())
        orch = _orchestrator(runner)
        request = InvokeRequest(
            query="order_count", namespace="shop", options={"dimensions": [{"name": "region", "value": "north"}]}
        )
        response = await orch.resolve(request)
        assert response.result.tier != 1
        runner.run_metric_query.assert_not_awaited()
        assert "no dimensions" in _step(response, StepId.T1_EXECUTE, "skipped").detail["reason"]

    async def test_tier1_sparql_metric_without_runner_skips_with_reason(self) -> None:
        orch = _orchestrator(None)
        response = await orch.resolve(InvokeRequest(query="order_count", namespace="shop"))
        assert response.result.tier != 1
        assert _step(response, StepId.T1_EXECUTE, "skipped").detail["reason"] == "graph sources are not enabled"
        orch._query_executor.execute.assert_not_awaited()


# ── A graph-only namespace ───────────────────────────────────────────────


def _graph_only(orch, *, governed: bool):
    from coa_common.constants import StructuredBackend
    from coa_serve.tier1.governed_route import GovernedOutcome

    from .test_orchestrator import _backend_registry

    orch._sources_registry = _backend_registry(StructuredBackend.RDF_SPARQL)
    if governed:
        orch._governed_tier1 = MagicMock(resolve=AsyncMock(return_value=GovernedOutcome()))
    return orch


class TestGraphOnlyNamespace:
    @pytest.mark.parametrize("governed", [False, True], ids=["governed-off", "governed-on"])
    async def test_graph_only_namespace_answers_sparql_metric_at_tier1(self, governed: bool) -> None:
        runner = _runner(_answer())
        orch = _graph_only(_orchestrator(runner), governed=governed)
        response = await orch.resolve(InvokeRequest(query="order_count", namespace="shop"))
        assert response.result.tier == 1
        runner.run_metric_query.assert_awaited_once()
        orch._query_executor.execute.assert_not_awaited()

    @pytest.mark.parametrize("governed", [False, True], ids=["governed-off", "governed-on"])
    async def test_graph_only_namespace_without_sparql_match_selects_graph_strategies(self, governed: bool) -> None:
        from coa_common.constants import StructuredBackend

        from .test_orchestrator import _spy_tier

        runner = _runner(_answer())
        orch = _graph_only(_orchestrator(runner), governed=governed)
        orch._metric_resolver.match.return_value = MetricMatch(found=False)
        spy = _spy_tier(orch)
        response = await orch.resolve(InvokeRequest(query="q", namespace="shop"))
        runner.run_metric_query.assert_not_awaited()
        assert spy.call_args.kwargs["structured_backends"] == {StructuredBackend.RDF_SPARQL}
        assert not {StepId.T1_METRIC_MATCH, StepId.T1_EXECUTE} & {s.step for s in response.result.trace}

    async def test_graph_only_namespace_known_without_sparql_metrics_skips_the_match(self) -> None:
        orch = _graph_only(_orchestrator(_runner(_answer())), governed=False)
        orch._metric_resolver.known_without_sparql_metrics.return_value = True
        response = await orch.resolve(InvokeRequest(query="order_count", namespace="shop"))
        assert response.result.tier != 1
        orch._metric_resolver.match.assert_not_awaited()

    async def test_graph_only_namespace_sql_metric_match_is_not_run(self) -> None:
        orch = _graph_only(_orchestrator(_runner(_answer())), governed=False)
        orch._metric_resolver.match.return_value = MetricMatch(
            found=True, metric_name="revenue", sql_template="SELECT 1", data_source_id="ds"
        )
        response = await orch.resolve(InvokeRequest(query="revenue", namespace="shop"))
        assert response.result.tier != 1
        orch._query_executor.execute.assert_not_awaited()


# ── SparqlStrategy.run_metric_query ──────────────────────────────────────


class TestRunMetricQuery:
    async def test_run_metric_query_runs_firewalled_select_on_named_source(self) -> None:
        h = _Harness(sources={"order-graph": _source("order-graph")}, bindings=[{"total": "42"}])
        answer = await h.strategy.run_metric_query(ORDER_COUNT, "shop", "order-graph", profile={}, timeout_s=10)
        assert isinstance(answer, MetricSparqlAnswer)
        assert answer.rows == [{"total": "42"}] and answer.columns == ["total"]
        assert answer.engine == "neptune" and answer.data_source_id == "order-graph"
        executed = h.client.query.call_args.args[0]
        assert "LIMIT" in executed and answer.sparql == executed

    async def test_run_metric_query_result_at_the_firewall_cap_is_truncated(self) -> None:
        rows = [{"s": str(i)} for i in range(DEFAULT_MAX_RESULTS)]
        h = _Harness(sources={"order-graph": _source("order-graph")}, bindings=rows)
        query = "PREFIX ex: <http://example.org/shop#> SELECT ?s WHERE { ?s a ex:Order }"
        answer = await h.strategy.run_metric_query(query, "shop", "order-graph", profile={}, timeout_s=10)
        assert isinstance(answer, MetricSparqlAnswer) and answer.truncated is True

    async def test_run_metric_query_own_limit_filled_exactly_is_not_truncated(self) -> None:
        h = _Harness(sources={"order-graph": _source("order-graph")}, bindings=[{"s": "a"}, {"s": "b"}])
        query = "PREFIX ex: <http://example.org/shop#> SELECT ?s WHERE { ?s a ex:Order } LIMIT 2"
        answer = await h.strategy.run_metric_query(query, "shop", "order-graph", profile={}, timeout_s=10)
        assert isinstance(answer, MetricSparqlAnswer) and answer.truncated is False

    async def test_run_metric_query_ask_answers_one_boolean_cell(self) -> None:
        h = _Harness(sources={"order-graph": _source("order-graph")})
        ask = "PREFIX ex: <http://example.org/shop#> ASK { ?o a ex:Order }"
        answer = await h.strategy.run_metric_query(ask, "shop", "order-graph", profile={}, timeout_s=10)
        assert isinstance(answer, MetricSparqlAnswer)
        assert (answer.rows, answer.columns) == ([{"result": True}], ["result"])

    async def test_run_metric_query_service_clause_is_refused_by_firewall(self) -> None:
        h = _Harness(sources={"order-graph": _source("order-graph")})
        query = "SELECT ?s WHERE { SERVICE <http://elsewhere.example/sparql> { ?s ?p ?o } }"
        refusal = await h.strategy.run_metric_query(query, "shop", "order-graph", profile={}, timeout_s=10)
        assert isinstance(refusal, MetricSparqlRefusal)
        assert (refusal.step, refusal.reason, refusal.detail["rule"]) == (
            "firewall",
            "sparql_firewall_rejected",
            "F5_federated",
        )
        h.client.query.assert_not_awaited()

    async def test_run_metric_query_sql_source_is_refused(self) -> None:
        h = _Harness(sources={"orders-db": _source("orders-db", sub_type="JDBC_DATABASE")})
        refusal = await h.strategy.run_metric_query(ORDER_COUNT, "shop", "orders-db", profile={}, timeout_s=10)
        assert isinstance(refusal, MetricSparqlRefusal) and refusal.step == "source"
        h.factory.assert_not_called()

    async def test_run_metric_query_grant_without_source_is_refused(self) -> None:
        h = _Harness(sources={"order-graph": _source("order-graph")})
        profile = {"tableAllowlist": ["other-source"]}
        refusal = await h.strategy.run_metric_query(ORDER_COUNT, "shop", "order-graph", profile=profile, timeout_s=10)
        assert isinstance(refusal, MetricSparqlRefusal) and refusal.reason == "sparql_grant_restricted"
        h.client.query.assert_not_awaited()

    async def test_run_metric_query_endpoint_failure_is_refusal_not_raise(self) -> None:
        h = _Harness(sources={"order-graph": _source("order-graph")})
        h.client.query.side_effect = RuntimeError("endpoint down")
        refusal = await h.strategy.run_metric_query(ORDER_COUNT, "shop", "order-graph", profile={}, timeout_s=10)
        assert isinstance(refusal, MetricSparqlRefusal)
        assert (refusal.step, refusal.detail["error"]) == ("execute", "RuntimeError")

    async def test_run_metric_query_cedar_deny_raises(self) -> None:
        h = _Harness(sources={"order-graph": _source("order-graph")})
        deny = FirewallResult(denied=True, authorized_sql="", reason="denied by policy")
        h.strategy._namespace_authorizer = MagicMock(authorize_namespace=MagicMock(return_value=deny))
        with pytest.raises(AccessDeniedError):
            await h.strategy.run_metric_query(ORDER_COUNT, "shop", "order-graph", profile={}, timeout_s=10)


async def test_a_fuzzy_sparql_metric_match_reports_its_similarity_not_a_deterministic_answer() -> None:
    runner = _runner(_answer())
    orch = _orchestrator(runner)
    orch._metric_resolver.match.return_value = replace(_sparql_match(), match_source="fuzzy", match_confidence=0.92)
    response = await orch.resolve(InvokeRequest(query="order_countt", namespace="shop"))
    assert response.result.tier == 1
    assert response.result.confidence.score == pytest.approx(0.92)
    assert response.result.confidence.rationale.startswith("Fuzzy metric near-match")
