# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Structured requests: a Playground sample prompt sent as an EvaluateMetrics call, answered by our engine.

The route replies are real: captured from the coa-dev EvaluateMetrics route (the metric Lambda at 64f4265).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from coa_common.constants import METRIC_SERVICE_LAMBDA_ARN_ENV
from coa_serve import structured_request
from coa_serve.exceptions import DataSourceUnavailableError
from coa_serve.metric_lambda_client import LambdaEvaluateMetricsClient
from coa_serve.models import ConfidenceScore, InvokeResponse, QueryResult, TraceStep
from coa_serve.schema_visibility import FULL_VISIBILITY

from .metric_route_stub import BUDGET_HEADER, FUNCTION, route_client

pytestmark = pytest.mark.unit

API = "https://api.example.test/prod/"


class _AllowAll:
    """A readMetric check that allows (the Cedar decision is covered in test_metric_lambda_transport)."""

    def can_read_metrics(self, namespace, profile):
        return True

    def schema_flags(self, namespace, profile):
        return {}


_ALLOW = _AllowAll()
FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures/structured_request/route_replies.json").read_text())
REPLIES = FIXTURE["replies"]
TOKEN = "Bearer eyJ.caller.token"
CONTEXT = SimpleNamespace(request_headers={"Authorization": TOKEN})

# The body the Playground sends today (use-playground-chat-sse.ts sendQuery), unchanged by structured requests.
OLD_PLAYGROUND_BODY = {
    "query": "How many housemates have a YouTube affinity above 0.8?",
    "namespace": "55b0d5f3-72aa-4c02-850f-901ccb2140b0",
    "requestId": "req-old",
    "options": {"mode": "standard"},
    "stream": True,
}


def _structured_body(name: str, **extra: object) -> dict:
    return {
        **OLD_PLAYGROUND_BODY,
        "requestId": f"req-{name}",
        "structuredRequest": REPLIES[name]["call"],
        "options": {"mode": "standard", "includeDebugInfo": True},
        **extra,
    }


class _Route:
    """The deployed route stand-in: answers with a captured reply and records each request it receives."""

    def __init__(self, status: int, body: object) -> None:
        self.status, self.body, self.requests = status, body, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.body, Exception):
            raise self.body
        return httpx.Response(self.status, json=self.body)


async def _collect(payload: dict, context: object = CONTEXT) -> list:
    from coa_serve.main import invoke

    return [item async for item in invoke(payload, context)]


def _done(events: list) -> dict:
    done = [e for e in events if isinstance(e, dict) and e.get("type") == "done"]
    assert len(done) == 1, events
    return done[0]["payload"]["result"]


def _error(events: list) -> dict:
    errors = [e for e in events if isinstance(e, dict) and e.get("type") == "error"]
    assert len(errors) == 1, events
    return errors[0]["payload"]


@pytest.fixture(autouse=True)
def serve(monkeypatch):
    """serve with a stub orchestrator, the admission gate allowing, and the engine client on a recording route."""
    import coa_serve.main as main_mod

    orchestrator = MagicMock()
    orchestrator.resolve = AsyncMock(
        return_value=InvokeResponse(
            result=QueryResult(
                tier=3,
                confidence=ConfidenceScore(score=0.5, rationale="stub"),
                trace=[TraceStep(step="t3.synthesize", status="success")],
                synthesized_answer="the old path",
            ),
            requestId="req-old",
        )
    )
    # The gates as they answer for an entitled caller (viewSource and viewOntology): the response scrub keeps
    # everything, and the orchestrator's artifact gates follow the caller's own opt-in.
    orchestrator.schema_visibility = lambda namespace, profile: FULL_VISIBILITY
    orchestrator.artifact_gates_for = lambda request: (request.options.get("includeDebugInfo") is True,) * 2

    # No validator here: an engine answer passes through (test_shacl_unvalidated_paths covers blocking).
    async def _pass_through(response, options, namespace, trace):
        return response

    orchestrator.guard_unvalidated_answer = _pass_through
    monkeypatch.setattr(main_mod, "_orchestrator", orchestrator)
    monkeypatch.setattr(main_mod, "_session_manager", None)
    monkeypatch.setattr(main_mod, "_session_metadata", None)
    monkeypatch.setattr(main_mod, "_sources_registry", None)
    monkeypatch.setattr(main_mod, "_structured_client", None)
    monkeypatch.setenv(METRIC_SERVICE_LAMBDA_ARN_ENV, FUNCTION)
    monkeypatch.setenv("ALLOW_BODY_IDENTITY", "true")  # the bodies here name no token identity
    with (
        patch("coa_serve.main._ensure_initialized", new_callable=AsyncMock),
        patch("coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=(None, None)),
    ):
        yield orchestrator


def _route(monkeypatch, name: str | None = None, status: int = 200, body: object = None) -> _Route:
    import coa_serve.main as main_mod

    route = _Route(status, REPLIES[name]["body"] if name else body)
    client = route_client(route, API)
    monkeypatch.setattr(main_mod, "_structured_client", client)
    return route


class TestClientsFirst:
    """Today's bodies keep their path; the structured field is optional and additive."""

    async def test_old_playground_body_still_resolves_through_the_orchestrator(self, serve, monkeypatch):
        route = _route(monkeypatch, "sql_single")
        result = _done(await _collect(dict(OLD_PLAYGROUND_BODY)))
        assert result["synthesizedAnswer"] == "the old path"
        serve.resolve.assert_awaited_once()
        assert route.requests == []

    async def test_structured_body_is_answered_by_the_engine_route_not_the_orchestrator(self, serve, monkeypatch):
        route = _route(monkeypatch, "sql_single")
        result = _done(await _collect(_structured_body("sql_single")))
        serve.resolve.assert_not_awaited()
        assert len(route.requests) == 1
        sent = route.requests[0]
        assert sent.method == "POST"
        assert str(sent.url) == f"{API}namespaces/{OLD_PLAYGROUND_BODY['namespace']}/evaluate-metrics"
        assert sent.headers["authorization"] == TOKEN
        assert json.loads(sent.content) == REPLIES["sql_single"]["call"]
        # The budget serve gives the function: the request's remaining time, under the route cap (130 s).
        assert 100_000 < int(sent.headers[BUDGET_HEADER]) <= 130_000
        assert result["tier"] == 1
        assert result["resultRows"] == [{"member_count": 9}]

    async def test_structured_body_without_stream_returns_the_same_result_shape(self, serve, monkeypatch):
        _route(monkeypatch, "sql_single")
        events = await _collect({k: v for k, v in _structured_body("sql_single").items() if k != "stream"})
        assert len(events) == 1
        assert events[0]["result"]["resultRows"] == [{"member_count": 9}]
        serve.resolve.assert_not_awaited()

    async def test_a_structured_request_that_is_not_an_object_is_a_validation_error(self, serve, monkeypatch):
        route = _route(monkeypatch, "sql_single")
        events = await _collect(_structured_body("sql_single", structuredRequest=["not", "an", "object"]))
        error = events[0]["payload"] if events[0].get("type") == "error" else events[0]
        assert error["statusCode"] == 400
        assert error["error"] == "ValidationError"
        assert route.requests == []
        serve.resolve.assert_not_awaited()


class TestAnswerShape:
    """The engine's reply in the existing QueryResult shape: rows, the compiled query, the engine label, the trace."""

    async def test_sql_answer_carries_the_compiled_sql(self, monkeypatch):
        _route(monkeypatch, "sql_single")
        result = _done(await _collect(_structured_body("sql_single")))
        assert result["queryUsed"] == REPLIES["sql_single"]["body"]["query"]
        assert "sparqlGenerated" not in result
        assert result["metadata"]["engine"] == structured_request.ENGINE_LABEL
        assert result["metadata"]["queryLanguage"] == "SQL"
        assert result["metadata"]["answerExecutions"] == 1

    async def test_graph_answer_carries_the_compiled_sparql(self, monkeypatch):
        _route(monkeypatch, "graph_single")
        result = _done(await _collect(_structured_body("graph_single")))
        assert result["sparqlGenerated"] == REPLIES["graph_single"]["body"]["query"]
        assert "queryUsed" not in result
        assert result["metadata"]["queryLanguage"] == "SPARQL"
        assert result["resultRows"] == [{"member_count": 9}]

    @pytest.mark.parametrize("name", ["sql_grouped", "graph_grouped"])
    async def test_grouped_answer_is_one_row_per_group(self, name, monkeypatch):
        _route(monkeypatch, name)
        result = _done(await _collect(_structured_body(name)))
        assert result["resultRows"] == [
            {"housemates.dma": "Hill Country", "member_count": 1},
            {"housemates.dma": "Lakeside", "member_count": 2},
            {"housemates.dma": "Metro East", "member_count": 1},
            {"housemates.dma": "Metro West", "member_count": 2},
        ]

    async def test_compiled_query_is_withheld_without_the_opt_in(self, monkeypatch):
        _route(monkeypatch, "sql_single")
        result = _done(await _collect(_structured_body("sql_single", options={"mode": "standard"})))
        assert "queryUsed" not in result
        assert "sparqlGenerated" not in result

    async def test_trace_records_the_engine_call(self, monkeypatch):
        _route(monkeypatch, "sql_single")
        events = await _collect(_structured_body("sql_single"))
        steps = [e["payload"] for e in events if isinstance(e, dict) and e.get("type") == "step"]
        assert [s["stepName"] for s in steps] == ["t1.evaluate"]
        trace = _done(events)["trace"]
        assert trace[0]["step"] == "t1.evaluate"
        assert trace[0]["status"] == "success"
        assert trace[0]["detail"]["route"] == "POST /namespaces/{namespaceId}/evaluate-metrics"
        assert trace[0]["detail"]["answerExecutions"] == 1

    @pytest.mark.parametrize("name", ["sql_refusal", "graph_refusal"])
    async def test_engine_refusal_is_shown_as_the_engine_answered_it(self, name, monkeypatch):
        _route(monkeypatch, name)
        result = _done(await _collect(_structured_body(name)))
        assert "unsupported_composition" in result["synthesizedAnswer"]
        assert result.get("resultRows") in (None, [])
        assert result["metadata"]["engineStatus"] == "refused"
        assert result["metadata"]["answerExecutions"] == 0
        assert "queryUsed" not in result


class TestFailures:
    """Every failure is typed and nothing is answered in the engine's place."""

    @pytest.mark.parametrize(("status", "code"), [(401, 403), (403, 403), (404, 404), (400, 400), (503, 502)])
    async def test_route_http_errors_are_typed(self, status, code, monkeypatch):
        _route(monkeypatch, status=status, body={"message": "from the route"})
        error = _error(await _collect(_structured_body("sql_single")))
        assert error["statusCode"] == code

    async def test_route_unreachable_is_502(self, monkeypatch):
        _route(monkeypatch, body=httpx.ConnectError("refused"))
        error = _error(await _collect(_structured_body("sql_single")))
        assert error["statusCode"] == 502

    @pytest.mark.parametrize("member", [None, ["not", "an", "object"]], ids=["object", "not-an-object"])
    async def test_without_a_route_the_member_is_ignored_and_the_tiers_answer(self, serve, member, monkeypatch):
        """With no metric API function configured (the default), a body carrying structuredRequest is answered as
        one without it: the member is not read, so neither a 503 nor a 400 comes back."""
        monkeypatch.delenv(METRIC_SERVICE_LAMBDA_ARN_ENV, raising=False)
        route = _route(monkeypatch, "sql_single")
        extra = {} if member is None else {"structuredRequest": member}
        body = _structured_body("sql_single", **extra)
        result = _done(await _collect(body))
        assert result["synthesizedAnswer"] == "the old path"
        serve.resolve.assert_awaited_once()
        assert route.requests == []

    async def test_no_bearer_token_is_never_sent_to_the_route(self, monkeypatch):
        route = _route(monkeypatch, "sql_single")
        error = _error(await _collect(_structured_body("sql_single"), context=None))
        assert error["statusCode"] == 401
        assert route.requests == []


class TestQueryLanguage:
    """The compiled query's language is read from the query itself: SPARQL 1.1 parses, SQL does not."""

    @pytest.mark.parametrize("name", ["graph_single", "graph_grouped"])
    def test_graph_queries_are_sparql(self, name):
        assert structured_request.query_language(REPLIES[name]["body"]["query"]) == "SPARQL"

    @pytest.mark.parametrize("name", ["sql_single", "sql_grouped"])
    def test_sql_queries_are_sql(self, name):
        assert structured_request.query_language(REPLIES[name]["body"]["query"]) == "SQL"


class TestQualifiersPassThrough:
    """M1: the engine's qualifiers reach the answer unchanged, assembled by ResponseAssembler."""

    def _qualified(self, name: str, **members: object) -> dict:
        return {**REPLIES[name]["body"], **members}

    async def test_overlap_of_a_grouped_answer_is_kept(self, monkeypatch):
        _route(monkeypatch, body=self._qualified("graph_grouped", overlap=True))
        result = _done(await _collect(_structured_body("graph_grouped")))
        assert result["metadata"]["overlap"] is True

    async def test_overlap_false_is_kept_too(self, monkeypatch):
        _route(monkeypatch, "graph_grouped")
        result = _done(await _collect(_structured_body("graph_grouped")))
        assert result["metadata"]["overlap"] is False

    async def test_grain_and_resolved_range_are_kept(self, monkeypatch):
        resolved = {"start": "2026-01-01", "end": "2026-02-01"}
        _route(monkeypatch, body=self._qualified("sql_single", grain="month", resolvedRange=resolved))
        result = _done(await _collect(_structured_body("sql_single")))
        assert result["metadata"]["grain"] == "month"
        assert result["metadata"]["resolvedRange"] == resolved

    async def test_remote_cancellation_of_a_refusal_is_kept(self, monkeypatch):
        _route(monkeypatch, body={**REPLIES["sql_refusal"]["body"], "remoteCancellation": "confirmed"})
        result = _done(await _collect(_structured_body("sql_refusal")))
        assert result["metadata"]["remoteCancellation"] == "confirmed"

    async def test_an_average_value_is_one_cell_per_part(self, monkeypatch):
        avg = {"avg": "0.75", "sum": "1.5", "count": 2}
        _route(monkeypatch, body={"status": "ok", "value": avg, "answerExecutions": 1, "query": "SELECT 1"})
        call = {**REPLIES["sql_single"]["call"], "metrics": ["avg_score"]}
        result = _done(await _collect(_structured_body("sql_single", structuredRequest=call)))
        assert result["resultRows"] == [{"avg_score.avg": "0.75", "avg_score.sum": "1.5", "avg_score.count": 2}]

    def test_the_shared_assembler_builds_the_result(self):
        from coa_serve.response_assembler import ResponseAssembler
        from coa_serve.trace import TraceCollector

        reply = REPLIES["sql_grouped"]
        result = ResponseAssembler().assemble_evaluated(
            namespace="ns", call=reply["call"], answer=reply["body"], trace=TraceCollector(), include_sql=True
        )
        assert result.tier == 1
        assert result.result_rows[0] == {"housemates.dma": "Hill Country", "member_count": 1}
        assert result.query_used == reply["body"]["query"]


class TestQueryLanguageNeverRaises:
    """m1: a query rdflib cannot prepare (an undeclared prefix) must not turn an answer into a 500."""

    def test_undeclared_prefix_is_unknown_not_an_exception(self):
        assert structured_request.query_language("SELECT ?x WHERE { ?x ex:p ?y }") == "unknown"

    async def test_an_answer_with_such_a_query_is_still_answered(self, monkeypatch):
        body = {**REPLIES["graph_single"]["body"], "query": "SELECT ?x WHERE { ?x ex:p ?y }"}
        _route(monkeypatch, body=body)
        result = _done(await _collect(_structured_body("graph_single")))
        assert result["resultRows"] == [{"member_count": 9}]
        assert result["metadata"]["queryLanguage"] == "unknown"
        assert result["queryUsed"] == body["query"]


class TestMetricFunction:
    """Only a Lambda function name or ARN is accepted as the metric API; anything else fails closed."""

    @pytest.mark.parametrize(
        "function",
        ["https://example.test/function", "arn:aws:lambda:us-west-2:123:function:x", "name with space", "a" * 65],
    )
    def test_other_values_fail_closed(self, function, monkeypatch):
        monkeypatch.setenv(METRIC_SERVICE_LAMBDA_ARN_ENV, function)
        with pytest.raises(structured_request.StructuredRequestsUnavailableError):
            structured_request.client_from_env(_ALLOW)

    @pytest.mark.parametrize("function", [FUNCTION, "coa-dev-metric-api"])
    def test_a_function_arn_or_name_is_accepted(self, function, monkeypatch):
        monkeypatch.setenv(METRIC_SERVICE_LAMBDA_ARN_ENV, function)
        assert isinstance(structured_request.client_from_env(_ALLOW), LambdaEvaluateMetricsClient)


class TestANonEntitledCallerGetsNoArtifacts:
    """The Playground always asks (includeDebugInfo=true), so the server gates alone decide."""

    async def test_asking_is_not_enough_without_the_view_rights(self, monkeypatch):
        import coa_serve.main as main_mod
        from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
        from coa_serve.tier2.sql_firewall import SQLFirewall

        from .test_orchestrator import _make_orchestrator

        # The real gates: the orchestrator's Cedar viewSource / viewOntology decisions, for the scrub and the
        # artifact gates alike.
        orch = _make_orchestrator()
        orch._firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
        main_mod._orchestrator.schema_visibility = orch.schema_visibility
        main_mod._orchestrator.artifact_gates_for = orch.artifact_gates_for
        for name in ("sql_single", "graph_single"):
            _route(monkeypatch, name)
            result = _done(await _collect(_structured_body(name)))  # the body asks: includeDebugInfo=true
            assert "queryUsed" not in result and "sparqlGenerated" not in result


@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize(("cap", "remaining", "expected"), [("130", 400, 130), ("130", 90, 90), ("60", 90, 60)])
async def test_governed_hop_uses_the_route_cap_and_the_remaining_budget(monkeypatch, preview, cap, remaining, expected):
    from coa_serve.models import InvokeRequest

    monkeypatch.setenv(structured_request.ROUTE_SECONDS_ENV, cap)
    route = _Route(503, {"message": "down"})  # the answer is not the subject: what the route was sent is
    client = route_client(route, API)
    request = InvokeRequest(query="count", namespace="demo", options={"execute": not preview})
    call = REPLIES["sql_single"]["call"]
    with pytest.raises(DataSourceUnavailableError):
        await structured_request.resolve(client, request, call, TOKEN, timeout_s=remaining)
    (sent,) = route.requests
    assert sent.headers["Authorization"] == TOKEN
    if preview:
        assert BUDGET_HEADER not in sent.headers  # CompileMetrics executes nothing and declares no timeoutMs
        assert sent.url.path.endswith("/evaluate-metrics/compile")
    else:
        assert sent.headers[BUDGET_HEADER] == str(expected * 1000)
