# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 route: read the catalog and labels, bind, and answer through the EvaluateMetrics route.

The answer, its trace and its refusals are the structured route's own (``structured_request.resolve``); graph
Tier 1 adds one ``t1.graph_match`` step with the bound call. A decline that recognised a segment becomes a
``DeclinedMetricContext`` for Tier 2.
"""

from __future__ import annotations

import json
import logging
import socket

import httpx
import pytest
import structlog
from coa_common.label_language import LabelPreference
from coa_serve import structured_request
from coa_serve.deadline import Deadline
from coa_serve.models import InvokeRequest
from coa_serve.tier1.graph import route as route_module
from coa_serve.tier1.graph.catalog import GraphCatalogReader
from coa_serve.tier1.graph.labels import GraphLabelReader
from coa_serve.tier1.graph.route import GraphOutcome, GraphTier1
from coa_serve.tier1.metric_types import GRAPH_MATCH_SOURCE
from coa_serve.trace import TraceCollector

from .graph_tier1_fakes import (
    API,
    HOST,
    NAMESPACE,
    ROUTE_REPLIES,
    SAMPLES,
    SCHEMA,
    TOKEN,
    FakeEndpoint,
    Route,
    client_cache,
    graph_source,
    registry,
)

pytestmark = pytest.mark.unit


def _answers() -> dict:
    replies = (ROUTE_REPLIES["graph_single"], ROUTE_REPLIES["graph_grouped"])
    return {json.dumps(r["call"], sort_keys=True): (200, r["body"]) for r in replies}


def _frozen_clock() -> float:
    return 0.0


class _Harness:
    def __init__(
        self, route: Route | None = None, endpoint: FakeEndpoint | None = None, source: dict | None = None
    ) -> None:
        self.route = route or Route(answers=_answers())
        self.endpoint = endpoint or FakeEndpoint()
        client = structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(self.route))
        # The caches' clock stands still: no test here is about expiry, and a slow runner must not expire them.
        labels = GraphLabelReader(registry(source), client_cache=client_cache(self.endpoint), time_fn=_frozen_clock)
        self.graph = GraphTier1(client, GraphCatalogReader(client, time_fn=_frozen_clock), labels)

    async def resolve(self, question: str, authorization: str | None = TOKEN, **options) -> GraphOutcome:
        self.trace = TraceCollector()
        request = InvokeRequest(query=question, namespace=NAMESPACE, options=options)
        # The orchestrator's artifact gates for an entitled caller: the opt-in decides.
        include = options.get("includeDebugInfo") is True
        return await self.graph.resolve(request, authorization, self.trace, include_sql=include, include_sparql=include)

    def step(self):
        (step,) = [s for s in self.trace.steps if s.step == "t1.graph_match"]
        return step


async def _events(h: _Harness, monkeypatch, question: str, event: str) -> list[dict]:
    # Its own processors and level: the global config may cache loggers or filter by level, by test order.
    capture = structlog.testing.LogCapture()
    level = structlog.make_filtering_bound_logger(logging.DEBUG)
    monkeypatch.setattr(route_module, "logger", structlog.wrap_logger(None, processors=[capture], wrapper_class=level))
    await h.resolve(question)
    return [e for e in capture.entries if e["event"] == event]


async def _declined_events(h: _Harness, monkeypatch, question: str) -> list[dict]:
    return await _events(h, monkeypatch, question, "graph_tier1_declined")


def _result(outcome: GraphOutcome) -> dict:
    assert outcome.response is not None
    return outcome.response.model_dump(by_alias=True, exclude_none=True, mode="json")["result"]


class TestAnswered:
    async def test_an_answered_question_is_logged_with_its_namespace_and_segment_count_only(self, monkeypatch):
        """As a decline is: the question stays in the caller's trace, and the log carries no word of it."""
        question = SAMPLES[0]["question"]
        (event,) = await _events(_Harness(), monkeypatch, question, "graph_tier1_answered")
        assert set(event) == {"event", "log_level", "namespace", "segments"}
        assert event["namespace"] == NAMESPACE and event["segments"] == 1
        words = {w.strip("?,.").lower() for w in question.split() if len(w) > 3}
        assert not any(w in str(v).lower() for v in event.values() for w in words)

    @pytest.mark.parametrize("execute", [True, False, "false"])
    async def test_an_unpinned_bound_question_uses_the_evaluate_metrics_route(self, execute):
        h = _Harness()
        outcome = await h.resolve(SAMPLES[0]["question"], includeDebugInfo=True, execute=execute)
        result = _result(outcome)
        assert (result["tier"], result["resultRows"]) == (1, [{"member_count": 9}])
        assert result["sparqlGenerated"] == ROUTE_REPLIES["graph_single"]["body"]["query"]
        assert h.route.posted() == [SAMPLES[0]["request"]]
        (post,) = [r for r in h.route.requests if r.method == "POST"]
        assert post.url.path.endswith("/evaluate-metrics")
        assert post.headers["authorization"] == TOKEN
        assert outcome.declined is None and outcome.recognised

    async def test_the_trace_records_the_bound_call_then_the_engine_call(self):
        h = _Harness()
        await h.resolve(SAMPLES[0]["question"])
        assert [s.step for s in h.trace.steps] == ["t1.graph_match", "t1.evaluate"]
        step = h.step()
        assert step.status == "success"
        assert step.detail["call"] == SAMPLES[0]["request"]
        assert (step.detail["spans"], step.detail["segments"]) == (["youtube"], ["appAffinity"])

    async def test_a_grouped_answer_is_one_row_per_group(self):
        outcome = await _Harness().resolve(SAMPLES[5]["question"])
        assert _result(outcome)["resultRows"] == [
            {"households.dma": "Hill Country", "member_count": 1},
            {"households.dma": "Lakeside", "member_count": 2},
            {"households.dma": "Metro East", "member_count": 1},
            {"households.dma": "Metro West", "member_count": 2},
        ]

    async def test_the_routes_refusal_is_the_answer_not_a_guess(self):
        h = _Harness(Route(answers={}))
        h.route.answers[json.dumps(SAMPLES[0]["request"], sort_keys=True)] = (400, {"message": "bad call"})
        with pytest.raises(structured_request.EngineRequestError):
            await h.resolve(SAMPLES[0]["question"])


class TestDeclined:
    async def test_a_decline_that_recognised_a_segment_carries_it_to_tier2(self):
        h = _Harness()
        outcome = await h.resolve("How many households have a TikTok app affinity above 0.8?")
        assert outcome.response is None and outcome.recognised
        declined = outcome.declined
        assert declined.match_source == GRAPH_MATCH_SOURCE
        assert declined.metric_name == "appAffinity+appAffinityAtLeast"
        assert f"?member <{SCHEMA}appAffinity> ?a ." in declined.sql_template
        assert "FILTER (?score >= ?minScore)" in declined.sql_template
        assert "tiktok" in declined.unhandled_qualifier
        assert h.route.posted() == []
        assert h.step().status == "declined"
        assert h.step().detail["recognised"] == ["appAffinity", "appAffinityAtLeast"]
        assert h.step().detail["governedDefinitionForwarded"] is True

    async def test_a_source_that_names_no_graph_declines_with_that_reason(self):
        source = graph_source()
        source["configuration"] = json.dumps({"store": "neptune", "dataEndpoint": HOST})
        h = _Harness(source=source)
        outcome = await h.resolve(SAMPLES[0]["question"])
        assert outcome.response is None
        assert h.step().status == "declined"
        assert h.step().detail["reason"] == "the namespace's graph source declares no named graph"
        assert h.route.posted() == []

    async def test_the_nine_conditions_sample_declines_without_calling_the_route(self):
        h = _Harness()
        outcome = await h.resolve(SAMPLES[6]["question"])
        assert outcome.response is None and outcome.declined is not None
        assert h.route.posted() == []

    async def test_a_named_grouping_decline_carries_its_code_in_the_trace(self):
        """Only a grouping decline adds 'code'; every other decline's detail is as frozen."""
        h = _Harness()
        await h.resolve("How many households have YouTube above 0.8 but not (news above 0.5 or comedy above 0.5)?")
        assert (h.step().status, h.step().detail["code"]) == ("declined", "excluded_group_not_served")
        assert h.route.posted() == []

    async def test_the_decline_log_never_quotes_the_question(self, monkeypatch):
        """The reason quotes the question, so it stays in the caller's trace and out of the log."""
        h = _Harness()
        events = await _declined_events(h, monkeypatch, "How many households have a Zyxwerty app affinity above 0.8?")
        assert [e.get("code") for e in events] == ["unnamed"]
        assert all("zyxwerty" not in str(value).lower() for event in events for value in event.values())
        assert "zyxwerty" in h.step().detail["reason"].lower()

    async def test_a_named_grouping_decline_logs_its_code(self, monkeypatch):
        question = "How many households have YouTube above 0.8 but not (news above 0.5 or comedy above 0.5)?"
        events = await _declined_events(_Harness(), monkeypatch, question)
        assert [e.get("code") for e in events] == ["excluded_group_not_served"]

    async def test_a_question_naming_nothing_in_the_graph_is_not_recognised(self):
        h = _Harness()
        outcome = await h.resolve("What is the capital of France?")
        assert outcome == GraphOutcome() and not outcome.recognised
        assert h.step().status == "declined"
        assert h.step().detail["recognised"] == []


class TestColdCatalog:
    async def test_a_cold_first_catalog_read_still_answers_in_tier1(self):
        h = _Harness(Route(answers=_answers(), catalog_timeouts=1))
        outcome = await h.resolve(SAMPLES[0]["question"])
        assert _result(outcome)["resultRows"] == [{"member_count": 9}]
        assert h.step().status == "success"

    async def test_the_catalog_retry_is_bounded_by_the_request_deadline(self, monkeypatch):
        h = _Harness(Route(answers=_answers(), catalog_timeouts=1))
        request = InvokeRequest(query=SAMPLES[0]["question"], namespace=NAMESPACE)
        deadline = Deadline(budget_s=3.0)
        monkeypatch.setattr(deadline, "elapsed_s", lambda: 1.0)
        await h.graph.resolve(request, TOKEN, TraceCollector(), deadline)
        catalog_reads = [r for r in h.route.requests if r.method == "GET"]
        assert len(catalog_reads) == 2
        assert [r.extensions["timeout"]["read"] for r in catalog_reads] == [2.0, 2.0]


class TestSkipped:
    async def test_no_caller_token_reads_nothing(self):
        h = _Harness()
        outcome = await h.resolve(SAMPLES[0]["question"], authorization=None)
        assert outcome == GraphOutcome()
        assert h.route.requests == [] and h.endpoint.queries == []
        assert (h.step().status, h.step().detail["reason"]) == ("skipped", "no caller token")

    async def test_an_unreadable_catalog_is_not_recognised(self):
        h = _Harness(Route(catalog_status=503, catalog={}))
        outcome = await h.resolve(SAMPLES[0]["question"])
        assert outcome == GraphOutcome()
        assert (h.step().status, h.step().detail["reason"]) == ("skipped", "catalog unavailable")

    async def test_a_namespace_in_another_language_is_left_to_tier2(self, monkeypatch):
        monkeypatch.setattr(route_module, "current_label_preference", lambda: LabelPreference("de"))
        h = _Harness()
        outcome = await h.resolve(SAMPLES[0]["question"])
        assert outcome == GraphOutcome()
        assert h.route.requests == []
        assert h.step().detail["reason"] == "namespace language de"


class TestDeterminism:
    async def test_every_sample_gives_the_same_call_a_hundred_times_without_a_network(self, monkeypatch):
        def no_network(*args, **kwargs):
            raise AssertionError("graph Tier 1 opened a socket")

        monkeypatch.setattr(socket.socket, "connect", no_network)
        h = _Harness()
        for sample in SAMPLES:
            first = await h.resolve(sample["question"])
            for _ in range(99):
                again = await h.resolve(sample["question"])
                assert (again.declined, again.response is None) == (first.declined, first.response is None)
        posted = h.route.posted()
        assert len(posted) == 600
        assert [posted[i * 100] for i in range(6)] == [s["request"] for s in SAMPLES[:6]]
        assert all(posted[i] == posted[(i // 100) * 100] for i in range(600))
        assert [r.method for r in h.route.requests].count("GET") == 1


async def test_examples_page_passes_the_requested_bound_to_the_engine():
    h = _Harness()
    call = {
        "segments": SAMPLES[0]["request"]["segments"],
        "read": "members",
        "maxMembers": 1,
    }
    members = [{"kind": "RDF_IRI", "value": "urn:member:0"}]
    h.route.answers[json.dumps(call, sort_keys=True)] = (200, {"status": "ok", "members": members})
    result = _result(
        await h.resolve("Give me 2 examples of households with a YouTube app affinity above 0.8", maxResults=1)
    )
    assert h.route.posted() == [call]
    assert result["resultRows"] == [{"member": members[0]}]


async def test_examples_use_a_deterministic_sample_instead_of_complete_cohort_admission():
    h = _Harness()
    call = {
        "segments": SAMPLES[0]["request"]["segments"],
        "read": "members",
        "maxMembers": 2,
    }
    members = [{"kind": "RDF_IRI", "value": f"urn:member:{n}"} for n in range(2)]
    h.route.answers[json.dumps(call, sort_keys=True)] = (200, {"status": "ok", "members": members})

    result = _result(
        await h.resolve("Give me 2 examples of households with a YouTube app affinity above 0.8", maxResults=100)
    )

    assert h.route.posted() == [call]
    assert result["resultRows"] == [{"member": member} for member in members]


async def test_example_call_executes_with_a_real_metric_graph_source_bound_below_one_hundred():
    measure_members = pytest.importorskip("coa_metric_graph.measure_members")
    models = pytest.importorskip("coa_metric_graph.models")
    call = {
        "segments": SAMPLES[0]["request"]["segments"],
        "read": "members",
        "maxMembers": 2,
    }
    members = [{"kind": "RDF_IRI", "value": f"urn:member:{n}"} for n in range(2)]
    h = _Harness()
    h.route.answers[json.dumps(call, sort_keys=True)] = (200, {"status": "ok", "members": members})
    source = models.Source(
        id="graph",
        dataset_path="graph.nt",
        graph="https://example.test/graph",
        predicates=(),
        max_rows=20,
        timeout_seconds=10.0,
    )

    result = _result(await h.resolve("Give me 2 examples of households with a YouTube app affinity above 0.8"))
    _, _, _, bound = measure_members.members_request(h.route.posted()[0], source)

    assert h.route.posted() == [call]
    assert bound == 2
    assert result["resultRows"] == [{"member": member} for member in members]


async def test_example_call_preserves_the_hundred_member_compatibility_cap():
    measure_members = pytest.importorskip("coa_metric_graph.measure_members")
    models = pytest.importorskip("coa_metric_graph.models")
    call = {
        "segments": SAMPLES[0]["request"]["segments"],
        "read": "members",
        "maxMembers": 100,
    }
    members = [{"kind": "RDF_IRI", "value": f"urn:member:{n}"} for n in range(100)]
    h = _Harness()
    h.route.answers[json.dumps(call, sort_keys=True)] = (200, {"status": "ok", "members": members})
    source = models.Source(
        id="graph",
        dataset_path="graph.nt",
        graph="https://example.test/graph",
        predicates=(),
        max_rows=100,
        timeout_seconds=10.0,
    )

    result = _result(await h.resolve("Give me 150 examples of households with a YouTube app affinity above 0.8"))
    _, _, _, bound = measure_members.members_request(h.route.posted()[0], source)

    assert h.route.posted() == [call]
    assert bound == 100
    assert result["resultRows"] == [{"member": member} for member in members]


async def test_graph_preset_before_value_applies_its_threshold():
    from copy import deepcopy

    from .graph_tier1_fakes import CATALOG_BODY

    body = deepcopy(CATALOG_BODY)
    segment = body["segments"][0]
    segment["presets"] = {"fans of": {"minScore": "0.8"}}
    h = _Harness(Route(catalog=body))
    await h.resolve("how many households are fans of YouTube?")
    assert h.route.posted() == [SAMPLES[0]["request"]]


async def test_graph_unregistered_qualifier_preserves_the_whole_question():
    h = _Harness()
    await h.resolve("how many households are YouTube dads with sports affinity?")
    assert not h.route.posted()


async def test_a_graph_preset_cannot_swallow_a_negation():
    from copy import deepcopy

    from .graph_tier1_fakes import CATALOG_BODY

    body = deepcopy(CATALOG_BODY)
    body["segments"][0]["presets"] = {"fans without": {"minScore": "0.8"}}
    h = _Harness(Route(catalog=body))
    await h.resolve("how many households are fans without YouTube?")
    assert not h.route.posted()


async def test_natural_language_governed_graph_hop_uses_the_configured_budget(monkeypatch):
    monkeypatch.setenv("QUERY_INTEGRATION_TIMEOUT_S", "60")
    h = _Harness()
    req = InvokeRequest(query=SAMPLES[0]["question"], namespace=NAMESPACE)
    outcome = await h.graph.resolve(req, TOKEN, TraceCollector(), deadline=Deadline(budget_s=105))
    assert outcome.response is not None
    (post,) = [request for request in h.route.requests if request.method == "POST"]
    assert post.extensions["timeout"]["read"] == 61
    assert post.headers["authorization"] == TOKEN


@pytest.mark.parametrize("request_prefix", ["Show me a", "Give me one"])
async def test_show_me_a_member_uses_the_authored_preset_and_returns_one_example(request_prefix):
    from copy import deepcopy

    from .graph_tier1_fakes import CATALOG_BODY, ID

    body = deepcopy(CATALOG_BODY)
    segment = next(s for s in body["segments"] if s["name"] == "genreAffinity")
    segment["presets"] = {"watches": {"minScore": "0.5"}}
    h = _Harness(Route(catalog=body))
    call = {
        "segments": [{"segment": "genreAffinity", "params": {"genre": ID + "genre/sports", "minScore": 0.5}}],
        "read": "members",
        "maxMembers": 1,
    }
    members = [{"kind": "RDF_IRI", "value": "urn:member:0"}]
    h.route.answers[json.dumps(call, sort_keys=True)] = (200, {"status": "ok", "members": members})
    result = _result(await h.resolve(f"{request_prefix} household that watches sports"))
    assert h.route.posted() == [call]
    assert result["resultRows"] == [{"member": members[0]}]
    assert not result["partial"]


async def test_singular_example_keeps_its_answer_when_the_consumer_returns_extra_members():
    from copy import deepcopy

    from .graph_tier1_fakes import CATALOG_BODY, ID

    body = deepcopy(CATALOG_BODY)
    segment = next(s for s in body["segments"] if s["name"] == "genreAffinity")
    segment["presets"] = {"watches": {"minScore": "0.5"}}
    h = _Harness(Route(catalog=body))
    call = {
        "segments": [{"segment": "genreAffinity", "params": {"genre": ID + "genre/sports", "minScore": 0.5}}],
        "read": "members",
        "maxMembers": 1,
    }
    members = [{"kind": "RDF_IRI", "value": f"urn:member:{n}"} for n in range(3)]
    h.route.answers[json.dumps(call, sort_keys=True)] = (200, {"status": "ok", "members": members})

    result = _result(await h.resolve("Show me a household that watches sports"))

    assert h.route.posted() == [call]
    assert result["resultRows"] == [{"member": members[0]}]
    assert result["synthesizedAnswer"] == "1 rows."
    assert not result["partial"]


@pytest.mark.parametrize(
    "question",
    [
        "Show me a household that watches sports",  # The fixture declares no such preset.
        "Show me a winner with YouTube above 0.8",  # The named subject is not a catalog entity.
        "Show me a household with YouTube above 0.8 ranked by score",
    ],
)
async def test_singular_example_preserves_the_subject_and_qualifiers(question):
    h = _Harness()
    await h.resolve(question)
    assert h.route.posted() == []
