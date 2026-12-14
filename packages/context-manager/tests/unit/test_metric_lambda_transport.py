# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed Tier 1 over the direct metric-API Lambda transport, the one way serve reaches EvaluateMetrics.

A call through API Gateway would be cut off at its 29 s integration limit (a 504 at ``t1.evaluate``). Serve invokes the
metric API function directly, as the MCP server does, with the caller's identity in a synthetic authorizer context
built from the token AgentCore validated. It applies exactly the caller's grants: the metric service reads them from
that context, and serve repeats the route's ``readMetric`` check (and its schema-visibility decisions) before it
invokes.
"""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from typing import Any

import jwt
import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from coa_common.constants import METRIC_SERVICE_LAMBDA_ARN_ENV
from coa_serve import structured_request
from coa_serve.deadline import Deadline
from coa_serve.exceptions import DataSourceUnavailableError
from coa_serve.metric_lambda_client import (
    DIRECT_STAGE,
    CedarMetricAccess,
    LambdaEvaluateMetricsClient,
    authorizer_context,
    read_bucket_s,
)
from coa_serve.models import InvokeRequest
from coa_serve.tier1.governed_route import GovernedCatalogReader, GovernedTier1
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.trace import TraceCollector

from .test_governed_route import NS, OK, _body

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

FUNCTION = "arn:aws:lambda:us-east-1:111122223333:function:coa-dev-metric-api"
TOKEN = "Bearer " + jwt.encode(
    {"sub": "sub-1", "email": "Analyst@Example.com", "groups": ["analysts", "east"]}, "k", algorithm="HS256"
)
PROFILE = {"userId": "analyst@example.com", "resourceRoles": [{"role": "data-analyst", "resourceUID": NS}]}
CALL = {"entity": "customer", "metrics": ["revenue"], "read": "count"}


def _proxy(status: int, body: Any) -> dict[str, Any]:
    return {"statusCode": status, "body": json.dumps(body)}


class _FakeLambda:
    """A boto Lambda client: records each invoke event and answers with ``reply(event)``."""

    def __init__(self, reply: Callable[[dict[str, Any]], dict[str, Any]], read_timeouts: list[int]) -> None:
        self.reply, self.events, self.read_timeouts = reply, [], read_timeouts

    def invoke(self, FunctionName: str, InvocationType: str, Payload: bytes) -> dict[str, Any]:  # noqa: N803
        assert FunctionName == FUNCTION and InvocationType == "RequestResponse"
        event = json.loads(Payload)
        self.events.append(event)
        outcome = self.reply(event)
        if "error" in outcome:
            raise outcome["error"]
        response: dict[str, Any] = {"Payload": io.BytesIO(json.dumps(outcome["payload"]).encode())}
        if outcome.get("function_error"):
            response["FunctionError"] = "Unhandled"
        return response


class _Access:
    """The route's authorizer decisions, recorded: ``readMetric`` and the two schema flags."""

    def __init__(self, may_read: bool = True, flags: dict[str, str] | None = None) -> None:
        self.may_read = may_read
        self.flags = {"canViewSource": "true", "canViewOntology": "false"} if flags is None else flags
        self.checks: list[tuple[str, dict]] = []

    def can_read_metrics(self, namespace: str, profile: Any) -> bool:
        self.checks.append((namespace, dict(profile)))
        return self.may_read

    def schema_flags(self, namespace: str, profile: Any) -> dict[str, str]:
        return dict(self.flags)


class _Harness:
    def __init__(self, reply: Callable[[dict[str, Any]], dict[str, Any]], *, may_read: bool = True) -> None:
        self.read_timeouts: list[int] = []
        self.fake = _FakeLambda(reply, self.read_timeouts)
        self.access = _Access(may_read)

        def client_for(read_timeout_s: int) -> _FakeLambda:
            self.read_timeouts.append(read_timeout_s)
            return self.fake

        self.client = LambdaEvaluateMetricsClient(FUNCTION, self.access, client_for)


def _answer(event: dict[str, Any]) -> dict[str, Any]:
    if event["httpMethod"] == "GET":
        return {"payload": _proxy(200, _body(True))}
    return {"payload": _proxy(200, OK)}


# ── the synthetic event ─────────────────────────────────────────────────────────────────────────


async def test_evaluate_invokes_the_function_with_the_callers_identity_in_the_authorizer_context() -> None:
    h = _Harness(_answer)
    status, body = await h.client.evaluate(NS, CALL, TOKEN, 40.0, PROFILE)
    assert (status, body) == (200, OK)
    (event,) = h.fake.events
    assert event["httpMethod"] == "POST"
    assert event["resource"] == "/namespaces/{namespaceId}/evaluate-metrics"
    assert event["path"] == f"/namespaces/{NS}/evaluate-metrics"
    assert event["pathParameters"] == {"namespaceId": NS}
    assert "Authorization" not in event["headers"] and TOKEN not in json.dumps(event)  # the function never reads it
    context = event["requestContext"]
    assert context["stage"] == DIRECT_STAGE == "mcp"  # the stage the metric service gives the direct-call budget
    assert context["authorizer"] == {
        "principalId": "Analyst@Example.com",
        "userId": "Analyst@Example.com",
        "sub": "sub-1",
        "email": "Analyst@Example.com",
        "groups": "analysts,east",
        "groupsJson": '["analysts","east"]',  # the complete list, which the grant read uses
        "globalRoles": "",
        "canViewSource": "true",  # what the authorizer adds to a readMetric context, decided by serve's Cedar
        "canViewOntology": "false",
    }


async def test_the_context_comes_from_the_token_never_from_the_request_profile() -> None:
    """The profile is request-body data a direct caller controls: a userId or globalRoles in it changes nothing."""
    profile = {**PROFILE, "userId": "someone-else@example.com", "sub": "other", "email": "other@example.com"}
    h = _Harness(_answer)
    await h.client.evaluate(NS, CALL, TOKEN, 40.0, profile)
    authorizer = h.fake.events[0]["requestContext"]["authorizer"]
    assert authorizer["email"] == authorizer["userId"] == "Analyst@Example.com"
    assert authorizer["sub"] == "sub-1"


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Basic abc",
        "Bearer not-a-jwt",
        "Bearer " + jwt.encode({"email": "a@example.com"}, "k", algorithm="HS256"),  # no sub
        "Bearer " + jwt.encode({"sub": "s"}, "k", algorithm="HS256"),  # no email: the route's authorizer denies it too
    ],
)
async def test_a_token_that_names_no_user_and_email_invokes_nothing(authorization: str | None) -> None:
    h = _Harness(_answer)
    assert (await h.client.evaluate(NS, CALL, authorization or "", 40.0, PROFILE))[0] == 403
    assert (await h.client.catalog(NS, authorization or "", 20.0, PROFILE))[0] == 403
    assert h.fake.events == []


async def test_the_route_s_read_metric_check_is_repeated_and_a_denial_invokes_nothing() -> None:
    h = _Harness(_answer, may_read=False)
    assert (await h.client.evaluate(NS, CALL, TOKEN, 40.0, PROFILE))[0] == 403
    assert (await h.client.catalog(NS, TOKEN, 20.0, PROFILE))[0] == 403
    assert h.fake.events == [] and h.access.checks == [(NS, PROFILE), (NS, PROFILE)]


async def test_a_call_without_a_resolved_profile_is_checked_against_none_and_denied() -> None:
    h = _Harness(_answer, may_read=False)
    assert (await h.client.evaluate(NS, CALL, TOKEN, 40.0))[0] == 403
    assert h.access.checks == [(NS, {})]


async def test_a_failing_read_check_denies() -> None:
    class _Exploding(_Access):
        def can_read_metrics(self, namespace: str, profile: Any) -> bool:
            raise RuntimeError("policy store down")

    client = LambdaEvaluateMetricsClient(FUNCTION, _Exploding(), lambda t: _FakeLambda(_answer, []))
    assert (await client.evaluate(NS, CALL, TOKEN, 40.0, PROFILE))[0] == 403


async def test_the_grace_is_settable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERVE_METRIC_READ_GRACE_SECONDS", "40")
    h = _Harness(_answer)
    await h.client.evaluate(NS, CALL, TOKEN, 87.5, PROFILE)
    assert h.read_timeouts == [150]  # 127.5 s


@pytest.mark.parametrize(("seconds", "bucket"), [(0.2, 30), (30, 30), (30.1, 60), (97.5, 120), (181, 210)])
def test_read_timeouts_fall_into_30_second_buckets(seconds: float, bucket: int) -> None:
    assert read_bucket_s(seconds) == bucket


def test_a_boto_client_is_built_once_per_bucket_on_its_own_session(monkeypatch: pytest.MonkeyPatch) -> None:
    import coa_serve.metric_lambda_client as mod

    built: list[int] = []

    class _Session:
        def client(self, name: str, config: Any) -> object:
            built.append(config.read_timeout)
            return object()

    monkeypatch.setattr(mod, "_CLIENTS", {})
    monkeypatch.setattr(mod.boto3.session, "Session", _Session)
    first, again, other = mod.boto_client_for(120), mod.boto_client_for(120), mod.boto_client_for(150)
    assert first is again and first is not other and built == [120, 150]


async def test_the_read_check_runs_off_the_event_loop() -> None:
    import threading

    seen: list[int] = []

    class _Threaded(_Access):
        def can_read_metrics(self, namespace: str, profile: Any) -> bool:
            seen.append(threading.get_ident())
            return True

    client = LambdaEvaluateMetricsClient(FUNCTION, _Threaded(), lambda t: _FakeLambda(_answer, []))
    await client.evaluate(NS, CALL, TOKEN, 40.0, PROFILE)
    assert seen and seen[0] != threading.get_ident()


async def test_a_cached_catalog_is_not_served_to_a_caller_who_no_longer_may_read() -> None:
    h = _Harness(_answer)
    reader = GovernedCatalogReader(h.client)
    assert await reader.views(NS, TOKEN, None, PROFILE)
    reads = len(h.fake.events)
    assert await reader.views(NS, TOKEN, None, PROFILE)  # a cache hit: no new invoke, same answer
    assert len(h.fake.events) == reads
    h.access.may_read = False
    assert await reader.views(NS, TOKEN, None, PROFILE) == ()


def test_authorizer_context_carries_the_resolved_global_roles_as_the_route_s_authorizer_does() -> None:
    context = authorizer_context(TOKEN, {"globalRoles": ["platform-viewer", "x"]})
    assert context is not None and context["globalRoles"] == "platform-viewer,x"
    assert authorizer_context(TOKEN, {"globalRoles": "not-a-list"})["globalRoles"] == ""  # type: ignore[index]


# ── the budget ──────────────────────────────────────────────────────────────────────────────────


async def test_the_callee_gets_the_budget_as_timeout_ms_and_the_callers_call_is_not_changed() -> None:
    h = _Harness(_answer)
    call = dict(CALL)
    await h.client.evaluate(NS, call, TOKEN, 87.5, PROFILE)
    assert json.loads(h.fake.events[0]["body"]) == {**CALL, "timeoutMs": 87_500}
    assert call == CALL


async def test_a_smaller_timeout_ms_in_the_call_stays() -> None:
    h = _Harness(_answer)
    await h.client.evaluate(NS, {**CALL, "timeoutMs": 5_000}, TOKEN, 87.5, PROFILE)
    assert json.loads(h.fake.events[0]["body"])["timeoutMs"] == 5_000


async def test_the_read_timeout_leaves_the_callee_room_to_refuse_first_even_after_a_cold_start() -> None:
    h = _Harness(_answer)
    await h.client.evaluate(NS, CALL, TOKEN, 87.5, PROFILE)
    assert h.read_timeouts == [120]  # 87.5 s budget + 10 s grace, rounded up to a 30 s bucket


async def test_resolve_sends_min_of_the_route_cap_and_the_remaining_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERVE_TIER1_ROUTE_SECONDS", "100")
    seen: list[float] = []

    class _Spy(LambdaEvaluateMetricsClient):
        async def evaluate(self, namespace, call, authorization, timeout_s, profile=None):  # type: ignore[no-untyped-def]
            seen.append(timeout_s)
            return 503, None  # the answer is not the subject: what the call was given is

    client = _Spy(FUNCTION, _Access(), lambda t: _FakeLambda(_answer, []))
    request = InvokeRequest(query="how many", namespace=NS, profile=PROFILE)
    for timeout_s in (170.0, 42.0):
        with pytest.raises(DataSourceUnavailableError):
            await structured_request.resolve(client, request, CALL, TOKEN, TraceCollector(), timeout_s)
    assert seen == [100.0, 42.0]


# ── failures: the refusal path a 504 takes today ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ({"function_error": True, "payload": {"errorMessage": "Task timed out after 120.00 seconds"}}, 502),
        ({"error": ReadTimeoutError(endpoint_url="https://lambda")}, 504),
        (
            {"error": ClientError({"Error": {"Code": "TooManyRequestsException", "Message": "slow down"}}, "Invoke")},
            429,
        ),
        ({"error": ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Invoke")}, 503),
        ({"payload": _proxy(504, {"message": "Gateway timeout"})}, 504),
    ],
    ids=["function-error", "read-timeout", "throttled", "invoke-denied", "proxy-504"],
)
async def test_every_failure_is_a_status_and_the_unavailable_refusal(reply: dict[str, Any], status: int) -> None:
    h = _Harness(lambda event: reply)
    assert (await h.client.evaluate(NS, CALL, TOKEN, 40.0, PROFILE))[0] == status
    trace = TraceCollector()
    request = InvokeRequest(query="how many", namespace=NS, profile=PROFILE)
    with pytest.raises(DataSourceUnavailableError):
        await structured_request.resolve(h.client, request, CALL, TOKEN, trace, 40.0)
    (step,) = [s for s in trace.steps if s.step == "t1.evaluate"]
    assert step.status == "error" and step.detail["httpStatus"] == status


async def test_a_governed_question_that_times_out_falls_through_with_engine_unavailable() -> None:
    def reply(event: dict[str, Any]) -> dict[str, Any]:
        if event["httpMethod"] == "GET":
            return {"payload": _proxy(200, _body(True))}
        return {"error": ReadTimeoutError(endpoint_url="https://lambda")}

    h = _Harness(reply)
    tier1 = GovernedTier1(h.client, GovernedCatalogReader(h.client), SpacyMatcher())
    request = InvokeRequest(query="how many customers bought jazz", namespace=NS, profile=PROFILE)
    outcome = await tier1.resolve(request, TOKEN, TraceCollector(), Deadline.from_budget(170))
    assert outcome.response is None and outcome.recognised
    assert outcome.refusal is not None and outcome.refusal.code == "engine_unavailable"
    assert outcome.refusal.metadata()["code"] == "engine_unavailable"


async def test_a_governed_question_is_answered_with_the_budget_clamped_to_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SERVE_TIER1_ROUTE_SECONDS", raising=False)
    h = _Harness(_answer)
    tier1 = GovernedTier1(h.client, GovernedCatalogReader(h.client), SpacyMatcher())
    request = InvokeRequest(query="how many customers bought jazz", namespace=NS, profile=PROFILE)
    outcome = await tier1.resolve(request, TOKEN, TraceCollector(), Deadline.from_budget(60))
    assert outcome.response is not None and outcome.response.result.tier == 1
    evaluate = [e for e in h.fake.events if e["httpMethod"] == "POST"]
    assert len(evaluate) == 1
    assert 55_000 < json.loads(evaluate[0]["body"])["timeoutMs"] <= 60_000  # the remaining deadline, not the cap
    catalog = [e for e in h.fake.events if e["httpMethod"] == "GET"]
    assert catalog and catalog[0]["resource"] == "/namespaces/{namespaceId}/evaluate-metrics/catalog"
    assert all(e["requestContext"]["authorizer"]["email"] == "Analyst@Example.com" for e in h.fake.events)


async def test_the_catalog_read_times_out_as_a_timeout_error_the_reader_already_handles() -> None:
    h = _Harness(lambda event: {"error": ReadTimeoutError(endpoint_url="https://lambda")})
    with pytest.raises(TimeoutError):
        await h.client.catalog(NS, TOKEN, 20.0, PROFILE)
    assert await GovernedCatalogReader(h.client).views(NS, TOKEN, None, PROFILE) == ()


# ── selection ───────────────────────────────────────────────────────────────────────────────────


def test_the_route_cap_defaults_to_130_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SERVE_TIER1_ROUTE_SECONDS", raising=False)
    assert structured_request.route_cap_s() == 130.0


def test_the_route_cap_is_settable_and_an_invalid_value_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERVE_TIER1_ROUTE_SECONDS", "130")
    assert structured_request.route_cap_s() == 130.0
    monkeypatch.setenv("SERVE_TIER1_ROUTE_SECONDS", "soon")
    assert structured_request.route_cap_s() == 130.0


def test_there_is_no_other_transport_to_select() -> None:
    """The REST client and the switch between transports are gone: the function ARN is the only setting."""
    assert not hasattr(structured_request, "transport")
    assert not hasattr(structured_request, "EvaluateMetricsClient")
    assert not hasattr(structured_request, "API_URL_ENV")
    assert structured_request.MetricClient is LambdaEvaluateMetricsClient


def test_the_client_is_built_from_the_function_arn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(METRIC_SERVICE_LAMBDA_ARN_ENV, FUNCTION)
    monkeypatch.delenv("SCL_DISABLE_CEDAR", raising=False)
    assert isinstance(structured_request.client_from_env(_Access()), LambdaEvaluateMetricsClient)


def test_a_function_name_is_accepted_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(METRIC_SERVICE_LAMBDA_ARN_ENV, "coa-dev-metric-api")
    assert isinstance(structured_request.client_from_env(_Access()), LambdaEvaluateMetricsClient)


def test_without_a_function_or_a_read_check_it_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(METRIC_SERVICE_LAMBDA_ARN_ENV, raising=False)
    with pytest.raises(structured_request.StructuredRequestsUnavailableError):
        structured_request.client_from_env(_Access())
    monkeypatch.setenv(METRIC_SERVICE_LAMBDA_ARN_ENV, FUNCTION)
    with pytest.raises(structured_request.StructuredRequestsUnavailableError):
        structured_request.client_from_env()


def test_it_is_not_built_when_cedar_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """No authorizer sits in front of a direct call, so serve's own readMetric check is the only one."""
    monkeypatch.setenv(METRIC_SERVICE_LAMBDA_ARN_ENV, FUNCTION)
    monkeypatch.setenv("SCL_DISABLE_CEDAR", "true")
    with pytest.raises(structured_request.StructuredRequestsUnavailableError):
        structured_request.client_from_env(_Access())
    monkeypatch.setenv("SCL_DISABLE_CEDAR", "false")
    assert isinstance(structured_request.client_from_env(_Access()), LambdaEvaluateMetricsClient)


def test_a_structured_request_is_read_only_where_a_function_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"structuredRequest": {"entity": "customer"}}
    monkeypatch.delenv(METRIC_SERVICE_LAMBDA_ARN_ENV, raising=False)
    assert structured_request.structured_call(body) is None
    monkeypatch.setenv(METRIC_SERVICE_LAMBDA_ARN_ENV, FUNCTION)
    assert structured_request.structured_call(body) == {"entity": "customer"}


def test_the_governed_tier1_is_built_with_the_cedar_read_metric_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_serve import main
    from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer

    monkeypatch.setenv(METRIC_SERVICE_LAMBDA_ARN_ENV, FUNCTION)
    monkeypatch.delenv("SCL_DISABLE_CEDAR", raising=False)
    monkeypatch.setattr(main, "_metric_access_check", None)
    tier1 = main._build_governed_tier1(SpacyMatcher(), object())  # type: ignore[arg-type]
    assert tier1 is not None
    access = tier1._client._access
    assert isinstance(access, CedarMetricAccess) and isinstance(access._cedar, RealCedarAuthorizer)
    assert main._metric_access() is access  # one evaluator, one policy cache


def test_the_governed_tier1_is_not_built_when_the_client_cannot_be(monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_serve import main

    monkeypatch.delenv(METRIC_SERVICE_LAMBDA_ARN_ENV, raising=False)
    assert main._build_governed_tier1(SpacyMatcher(), object()) is None  # type: ignore[arg-type]


def test_a_function_that_is_not_a_lambda_arn_or_name_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(METRIC_SERVICE_LAMBDA_ARN_ENV, "https://evil.example/function")
    with pytest.raises(structured_request.StructuredRequestsUnavailableError):
        structured_request.client_from_env(_Access())


# ── the Cedar decisions ─────────────────────────────────────────────────────────────────────────


class _Cedar:
    """A CedarAuthorizer double answering each right from a table, or raising."""

    def __init__(self, **rights: Any) -> None:
        self.rights = rights

    def _answer(self, right: str) -> bool:
        value = self.rights.get(right, False)
        if isinstance(value, Exception):
            raise value
        return value

    def can_read_metrics(self, *, namespace: str, profile: dict) -> bool:
        return self._answer("read")

    def can_view_source(self, *, namespace: str, profile: dict) -> bool:
        return self._answer("source")

    def can_view_ontology(self, *, namespace: str, profile: dict) -> bool:
        return self._answer("ontology")


def test_cedar_access_answers_read_metric_and_withholds_whatever_it_cannot_decide() -> None:
    access = CedarMetricAccess(_Cedar(read=True, source=True, ontology=RuntimeError("down")))  # type: ignore[arg-type]
    assert access.can_read_metrics(NS, PROFILE) is True
    assert access.schema_flags(NS, PROFILE) == {"canViewSource": "true", "canViewOntology": "false"}
    assert CedarMetricAccess(_Cedar(read=RuntimeError("down"))).can_read_metrics(NS, PROFILE) is False  # type: ignore[arg-type]
    assert CedarMetricAccess(_Cedar()).schema_flags(NS, PROFILE) == {  # type: ignore[arg-type]
        "canViewSource": "false",
        "canViewOntology": "false",
    }


async def test_the_schema_flags_travel_as_the_authorizer_would_send_them() -> None:
    cedar = _Cedar(read=True, source=True, ontology=True)
    client = LambdaEvaluateMetricsClient(FUNCTION, CedarMetricAccess(cedar), lambda t: _FakeLambda(_answer, []))  # type: ignore[arg-type]
    fake = _FakeLambda(_answer, [])
    client._client_for = lambda t: fake
    await client.evaluate(NS, CALL, TOKEN, 40.0, PROFILE)
    authorizer = fake.events[0]["requestContext"]["authorizer"]
    assert (authorizer["canViewSource"], authorizer["canViewOntology"]) == ("true", "true")


async def test_a_caller_without_the_schema_rights_is_invoked_with_them_withheld() -> None:
    cedar = _Cedar(read=True)
    fake = _FakeLambda(_answer, [])
    client = LambdaEvaluateMetricsClient(FUNCTION, CedarMetricAccess(cedar), lambda t: fake)  # type: ignore[arg-type]
    assert (await client.evaluate(NS, CALL, TOKEN, 40.0, PROFILE))[0] == 200
    authorizer = fake.events[0]["requestContext"]["authorizer"]
    assert (authorizer["canViewSource"], authorizer["canViewOntology"]) == ("false", "false")


async def test_a_caller_cedar_does_not_admit_invokes_nothing() -> None:
    fake = _FakeLambda(_answer, [])
    client = LambdaEvaluateMetricsClient(FUNCTION, CedarMetricAccess(_Cedar(read=False)), lambda t: fake)  # type: ignore[arg-type]
    assert (await client.evaluate(NS, CALL, TOKEN, 40.0, PROFILE))[0] == 403
    assert (await client.compile(NS, CALL, TOKEN, 40.0, PROFILE))[0] == 403
    assert (await client.catalog(NS, TOKEN, 20.0, PROFILE))[0] == 403
    assert fake.events == []


# ── CompileMetrics ──────────────────────────────────────────────────────────────────────────────


async def test_compile_invokes_the_compile_route_without_a_timeout_ms() -> None:
    h = _Harness(lambda event: {"payload": _proxy(200, {"status": "ok", "language": "SQL", "query": "SELECT 1"})})
    status, body = await h.client.compile(NS, {**CALL, "timeoutMs": 5_000}, TOKEN, 40.0, PROFILE)
    assert (status, body["language"]) == (200, "SQL")
    (event,) = h.fake.events
    assert event["resource"] == "/namespaces/{namespaceId}/evaluate-metrics/compile"
    assert json.loads(event["body"]) == CALL  # CompileMetrics declares no timeoutMs: one sent is refused
    assert event["requestContext"]["stage"] == DIRECT_STAGE


# ── the log of an invoke ────────────────────────────────────────────────────────────────────────


async def test_each_invoke_logs_the_budget_it_sends_and_the_read_timeout() -> None:
    """A call cut at a deadline can be read against the budget serve sent, in the log line of the invoke."""
    from structlog.testing import capture_logs

    h = _Harness(_answer)
    with capture_logs() as logs:
        await h.client.evaluate(NS, CALL, TOKEN, 280.0, PROFILE)
    (line,) = [entry for entry in logs if entry["event"] == "metric_lambda_invoke"]
    assert line["stage"] == "mcp" and line["timeout_ms_sent"] == 280_000 and line["read_timeout_s"] == 300
    assert json.loads(h.fake.events[0]["body"])["timeoutMs"] == 280_000


async def test_the_governed_call_logs_the_cap_and_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from structlog.testing import capture_logs

    monkeypatch.setenv("SERVE_TIER1_ROUTE_SECONDS", "280")
    h = _Harness(lambda event: {"payload": _proxy(503, {"message": "down"})})
    request = InvokeRequest(query="q", namespace=NS, profile=PROFILE)
    with capture_logs() as logs, pytest.raises(DataSourceUnavailableError):
        await structured_request.resolve(h.client, request, CALL, TOKEN, timeout_s=700.0)
    (line,) = [entry for entry in logs if entry["event"] == "governed_call_budget"]
    assert line["route_cap_s"] == 280.0 and line["request_remaining_s"] == 700.0 and line["budget_s"] == 280.0
