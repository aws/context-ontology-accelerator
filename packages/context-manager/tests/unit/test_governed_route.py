# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed Tier 1: the shared matcher over the evaluate catalog, answered through the EvaluateMetrics route.

The same question over a SQL and a graph catalog sends the same call. An engine refusal, a malformed-call 400 or an
unavailable engine fall through to the tiers after it; a denied caller does not.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import encode_dataset
from coa_common.governed_model.entities import encode_entity
from coa_common.governed_model.relationships import encode_relationship
from coa_common.governed_model.segments import encode_segment
from coa_common.governed_model.sources import source_from_record
from coa_serve.deadline import Deadline
from coa_serve.exceptions import AccessDeniedError
from coa_serve.models import InvokeRequest
from coa_serve.tier1.composer.evaluate import configured_max_members
from coa_serve.tier1.governed_route import (
    CATALOG_READ_TIMEOUT_S,
    REFUSAL_POLICY_ENV,
    GovernedCatalogReader,
    GovernedTier1,
    member_page,
    names_entity,
    refusal_policy,
)
from coa_serve.tier1.matcher.cascade import CascadeMatcher
from coa_serve.tier1.matcher.llm import LLMMatcher, ProposedIntent
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.matcher_catalog import MatcherView
from coa_serve.tier1.metric_types import FragmentMetric, MemberSpace, MetricDefinition
from coa_serve.tier1.values import MappingValueResolver
from coa_serve.trace import TraceCollector

from .metric_route_stub import BUDGET_HEADER, route_client
from .test_matcher_catalog import NS, _docs

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

API = "https://abc123def4.execute-api.us-east-1.amazonaws.com/prod/"
TOKEN = "Bearer caller-token"
OK = {"status": "ok", "value": 7, "answerExecutions": 1}


def _body(sql: bool) -> dict:
    cat = Catalog()
    record = (
        {"sourceId": "music_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
        if sql
        else {"sourceId": "music_graph", "sourceSubType": "RDF_SPARQL"}
    )
    cat.register_source(NS, source_from_record(record))
    for kind, doc in _docs(sql):
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    return json.loads(
        json.dumps(
            {
                "entities": [{"entityId": e.entity_id, **encode_entity(e)} for e in cat.entities(NS)],
                "datasets": [encode_dataset(d) for d in cat.datasets(NS)],
                "relationships": [encode_relationship(r) for r in cat.relationships(NS)],
                "segments": [{"segmentId": s.segment_id, **encode_segment(s)} for s in cat.segments(NS)],
                "metrics": [],
            }
        )
    )


class _Route:
    def __init__(self, catalog: dict, *, catalog_status: int = 200, status: int = 200, answer: dict = OK) -> None:
        self.catalog, self.catalog_status, self.status, self.answer = catalog, catalog_status, status, answer
        self.calls: list[dict] = []
        self.catalog_reads = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == TOKEN
        if request.method == "GET":
            self.catalog_reads += 1
            return httpx.Response(self.catalog_status, json=self.catalog)
        self.calls.append(json.loads(request.content))
        return httpx.Response(self.status, json=self.answer)


def _tier1(route: _Route) -> GovernedTier1:
    client = route_client(route, API)
    return GovernedTier1(client, GovernedCatalogReader(client), SpacyMatcher())


async def _ask(tier1: GovernedTier1, question: str, token: str | None = TOKEN, trace: TraceCollector | None = None):
    return await tier1.resolve(InvokeRequest(query=question, namespace=NS), token, trace or TraceCollector())


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
async def test_a_question_is_answered_through_the_route_with_the_same_call_on_both_back_ends(sql: bool) -> None:
    route = _Route(_body(sql))
    outcome = await _ask(_tier1(route), "how many customers bought jazz")
    assert outcome.response is not None and outcome.response.result.tier == 1
    assert route.calls == [
        {"entity": "customer", "segments": [{"segment": "boughtGenre", "params": {"genre": "Jazz"}}], "read": "count"}
    ]


async def test_the_trace_records_the_shaped_call_and_its_back_end() -> None:
    route, trace = _Route(_body(False)), TraceCollector()
    await _ask(_tier1(route), "customers in the us who bought rap", trace=trace)
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.status == "success"
    assert step.detail["backend"] == "graph"
    assert step.detail["call"]["segments"] == [
        {"segment": "livesIn", "params": {"country": "USA"}},
        {"segment": "boughtGenre", "params": {"genre": "Hip Hop/Rap"}},
    ] or step.detail["call"]["segments"] == [
        {"segment": "boughtGenre", "params": {"genre": "Hip Hop/Rap"}},
        {"segment": "livesIn", "params": {"country": "USA"}},
    ]


async def test_without_a_caller_token_nothing_is_read() -> None:
    route = _Route(_body(True))
    outcome = await _ask(_tier1(route), "how many customers bought jazz", token=None)
    assert outcome.response is None and route.catalog_reads == 0 and route.calls == []


async def test_an_unreadable_catalog_answers_nothing() -> None:
    route = _Route(_body(True), catalog_status=503)
    outcome = await _ask(_tier1(route), "how many customers bought jazz")
    assert outcome.response is None and route.calls == []


class _ColdCatalog(_Route):
    """A catalog route whose first read times out, as a cold metric Lambda does."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and self.catalog_attempts == 0:
            self.catalog_attempts += 1
            raise httpx.ReadTimeout("cold start", request=request)
        return super().__call__(request)

    catalog_attempts = 0


async def test_a_caller_whose_deadline_runs_out_stops_waiting_but_the_read_goes_on_for_the_others() -> None:
    client = _CountingClient(_four_entities(), delay_s=0.2)
    reader = GovernedCatalogReader(client)  # type: ignore[arg-type]
    short = Deadline(budget_s=0.03)  # less time than the read takes
    first, joiner = await asyncio.gather(reader.views(NS, TOKEN, short), reader.views(NS, TOKEN, None))
    assert first == () and len(joiner) == 4  # the joiner is not cut short by the first caller's budget
    assert client.reads == 1
    assert len(await reader.views(NS, TOKEN, None)) == 4 and client.reads == 1  # and nothing was remembered as failed


async def test_a_read_is_given_its_full_time_whatever_the_first_caller_has_left() -> None:
    client = _CountingClient(_four_entities(), delay_s=0.0)
    seen: list[float] = []
    real = client.catalog

    async def catalog(namespace: str, authorization: str, timeout_s: float, profile: object = None):
        seen.append(timeout_s)
        return await real(namespace, authorization, timeout_s, profile)

    client.catalog = catalog  # type: ignore[method-assign]
    await GovernedCatalogReader(client).views(NS, TOKEN, Deadline(budget_s=CATALOG_READ_TIMEOUT_S / 4))  # type: ignore[arg-type]
    assert seen == [CATALOG_READ_TIMEOUT_S]


async def test_a_read_given_its_full_time_that_fails_is_remembered_for_a_moment() -> None:
    route = _ColdCatalog(_body(True))
    tier1 = _tier1(route)
    assert (await _ask(tier1, "how many customers bought jazz")).response is None
    assert (await _ask(tier1, "how many customers bought jazz")).response is None
    assert route.catalog_attempts == 1 and route.catalog_reads == 0  # no second read within the failure's memory


async def test_the_catalog_is_read_once_per_namespace_and_caller() -> None:
    route = _Route(_body(True))
    tier1 = _tier1(route)
    await _ask(tier1, "how many customers bought jazz")
    await _ask(tier1, "how many customers bought rock")
    assert route.catalog_reads == 1 and len(route.calls) == 2


async def test_an_unshaped_question_declines_without_calling_the_route() -> None:
    route = _Route(_body(True))
    outcome = await _ask(_tier1(route), "what is the weather in paris")
    assert outcome.response is None and not outcome.recognised and route.calls == []


@pytest.mark.parametrize(
    ("status", "answer"),
    [
        (200, {"status": "refused", "code": "unsupported_feature", "answerExecutions": 0}),
        (400, {"message": "bad"}),
        (503, {"message": "down"}),
    ],
    ids=["engine-refusal", "malformed-call", "engine-unavailable"],
)
async def test_a_refused_or_failed_call_falls_through_to_the_next_tiers(status: int, answer: dict) -> None:
    route = _Route(_body(True), status=status, answer=answer)
    outcome = await _ask(_tier1(route), "how many customers bought jazz")
    assert outcome.response is None and outcome.recognised and len(route.calls) == 1


UNUSABLE = {
    "status": "refused",
    "code": "graph_source_unusable",
    "message": "graph source 'music_graph' is PENDING, not APPROVED; verify the source to evaluate its metrics",
    "answerExecutions": 0,
}


@pytest.mark.parametrize(
    ("status", "answer", "code", "message"),
    [
        (200, UNUSABLE, "graph_source_unusable", UNUSABLE["message"]),
        (200, {"status": "refused", "code": "unsupported_feature", "answerExecutions": 0}, "unsupported_feature", ""),
        (400, {"message": "bad call"}, "route_rejected", "bad call"),
        (503, {"message": "internal detail"}, "engine_unavailable", ""),
    ],
    ids=["unusable-source", "no-message", "malformed-call", "engine-unavailable"],
)
async def test_a_refusal_keeps_its_code_and_message_for_the_later_tiers(
    status: int, answer: dict, code: str, message: str
) -> None:
    route = _Route(_body(False), status=status, answer=answer)
    outcome = await _ask(_tier1(route), "how many customers bought jazz")
    assert outcome.response is None and outcome.refusal is not None
    assert (outcome.refusal.entity, outcome.refusal.backend) == ("customer", "graph")
    assert (outcome.refusal.code, outcome.refusal.message) == (code, message)


async def test_the_evaluate_trace_step_records_the_refusal_code_and_message() -> None:
    route, trace = _Route(_body(False), answer=UNUSABLE), TraceCollector()
    await _ask(_tier1(route), "how many customers bought jazz", trace=trace)
    (step,) = [s for s in trace.steps if s.step == "t1.evaluate"]
    assert step.status == "refused"
    assert step.detail["refusalCode"] == "graph_source_unusable"
    assert step.detail["refusalMessage"] == UNUSABLE["message"]


async def test_a_route_rejection_records_the_route_s_message_but_a_server_failure_does_not() -> None:
    for status, shown in ((400, "bad call"), (503, None)):
        route, trace = _Route(_body(True), status=status, answer={"message": "bad call"}), TraceCollector()
        await _ask(_tier1(route), "how many customers bought jazz", trace=trace)
        (step,) = [s for s in trace.steps if s.step == "t1.evaluate"]
        assert step.detail.get("message") == shown


async def test_under_the_answer_policy_the_engine_s_refusal_is_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(REFUSAL_POLICY_ENV, "answer")
    route = _Route(_body(False), answer=UNUSABLE)
    outcome = await _ask(_tier1(route), "how many customers bought jazz")
    assert outcome.response is not None and outcome.refusal is not None
    meta = outcome.response.result.metadata
    assert (meta["engineStatus"], meta["refusal"]) == ("refused", "graph_source_unusable")
    assert meta["refusalMessage"] == UNUSABLE["message"]


@pytest.mark.parametrize(("value", "policy"), [("ANSWER", "answer"), ("bogus", "fallthrough")])
def test_the_refusal_policy_defaults_to_falling_through(
    monkeypatch: pytest.MonkeyPatch, value: str, policy: str
) -> None:
    monkeypatch.setenv(REFUSAL_POLICY_ENV, value)
    assert refusal_policy() == policy


async def test_a_question_naming_a_governed_metric_s_synonym_evaluates_that_metric() -> None:
    """The metric's filter (a segment and its values) is the engine's to apply: the call names the metric."""
    body = _body(False)
    lives = next(s for s in body["segments"] if s["name"] == "livesIn")
    metric = {
        "name": "domestic_count",
        "dataset": "customers",
        "measure": {"agg": "COUNT_DISTINCT", "field": "customers.customer_id"},
        "filters": [{"segment": lives["segmentId"], "values": {"country": "USA"}}],
        "aiContext": {"synonyms": ["home market count"]},
    }
    body["metrics"] = [{"metricId": "m-domestic", **metric}]
    route = _Route(body)
    outcome = await _ask(_tier1(route), "what is the home market count?")
    assert outcome.response is not None
    assert route.calls == [
        {
            "entity": "customer",
            "segments": [{"segment": "livesIn", "params": {"country": "USA"}}],
            "metrics": ["domestic_count"],
        }
    ]


async def test_a_denied_caller_is_final() -> None:
    route = _Route(_body(True), status=403, answer={"message": "Forbidden"})
    with pytest.raises(AccessDeniedError):
        await _ask(_tier1(route), "how many customers bought jazz")


async def test_each_caller_matches_over_the_catalog_their_own_grant_reads() -> None:
    # The route lists only what the caller's allowedMetrics grant permits; a view read for one caller is never
    # matched for another.
    full, granted = _body(True), {**_body(True), "segments": []}
    calls: list[dict] = []

    def route(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=full if request.headers["Authorization"] == TOKEN else granted)
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=OK)

    client = route_client(route, API)
    tier1 = GovernedTier1(client, GovernedCatalogReader(client), SpacyMatcher())
    await _ask(tier1, "how many customers bought jazz")
    restricted = await _ask(tier1, "how many customers bought jazz", token="Bearer other-caller")
    assert restricted.response is None and len(calls) == 1


def _body_with_average(sql: bool) -> dict:
    body = _body(sql)
    (lines,) = [d for d in body["datasets"] if d["name"] == "lines"]
    amount: dict = {"name": "amount", "datatype": "decimal"}
    if not sql:
        amount["expr"] = {"predicate": "https://example.test/music/amount"}
    lines["fields"].append(amount)
    metric = {"name": "avg_amount", "dataset": "lines", "measure": {"agg": "AVG", "field": "lines.amount"}}
    body["metrics"] = [{"metricId": "m-avg", **metric}]
    return body


class _Proposes:
    """A model stand-in that proposes one intent, whatever the question."""

    def __init__(self, intent: dict) -> None:
        self.intent = ProposedIntent.model_validate(intent)

    async def extract(self, question: str, catalog: object, values: object, language: str) -> ProposedIntent:
        return self.intent


async def test_a_graph_average_answers_with_its_avg_not_a_row_count() -> None:
    # The graph route replies to an AVG as {avg, sum, count}; the answer reads the avg and no cell is a dict.
    answer = {"status": "ok", "value": {"avg": "4.2", "sum": "21", "count": 5}, "answerExecutions": 1}
    route = _Route(_body_with_average(False), answer=answer)
    client = route_client(route, API)
    jazz = {"metric": "boughtGenre", "params": {"genre": "jazz"}}
    matcher = LLMMatcher(_Proposes({"conditions": [jazz], "read": "count", "measure": "avg_amount"}))
    outcome = await _ask(GovernedTier1(client, GovernedCatalogReader(client), matcher), "average amount of jazz buyers")
    (call,) = route.calls
    assert call["metrics"] == ["avg_amount"]
    result = outcome.response.result
    assert result.synthesized_answer == "avg_amount: 4.2"
    assert not any(isinstance(v, dict) for row in result.result_rows or [] for v in row.values())


async def test_a_question_two_entities_shape_is_ambiguous_and_never_sent() -> None:
    # A second entity over the same member dataset: both views shape "bought jazz", so neither is guessed.
    body = _body(True)
    (customer,) = body["entities"]
    body["entities"].append({**customer, "entityId": "listener", "name": "listener"})
    route, trace = _Route(body), TraceCollector()
    outcome = await _ask(_tier1(route), "how many customers bought jazz", trace=trace)
    assert outcome.response is None and outcome.recognised and route.calls == []
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.status == "ambiguous" and sorted(step.detail["entities"]) == ["customer", "listener"]


def _two_entities() -> dict:
    """``customer`` (subject "buyers") and ``listener`` (subject "listeners") over the same member dataset."""
    body = _body(True)
    (customer,) = body["entities"]
    listener = {**customer, "entityId": "listener", "name": "listener", "matching": {"subject": ["listeners"]}}
    body["entities"].append(listener)
    return body


def _both_shape(route: _Route, subjects: list[str] | None = None) -> GovernedTier1:
    # The model shapes the question for every entity, as when it ignores the subject word; ``subjects`` is what it
    # says the question counts or lists (none: it names no subject).
    client = route_client(route, API)
    jazz = {"metric": "boughtGenre", "params": {"genre": "jazz"}}
    proposal = {"conditions": [jazz], "read": "count", "subjects": subjects or []}
    return GovernedTier1(client, GovernedCatalogReader(client), LLMMatcher(_Proposes(proposal)))


@pytest.mark.parametrize(("question", "entity"), [("how many buyers bought jazz", "customer"),
                                                   ("How many LISTENERS bought jazz?", "listener")])  # fmt: skip
async def test_when_two_entities_shape_a_question_the_one_it_names_answers(question: str, entity: str) -> None:
    route, trace = _Route(_two_entities()), TraceCollector()
    outcome = await _ask(_both_shape(route, [question.split()[2]]), question, trace=trace)
    assert outcome.response is not None and [call["entity"] for call in route.calls] == [entity]
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert (step.status, step.detail["entity"], step.detail["chosenBy"]) == ("success", entity, "subject")


@pytest.mark.parametrize(
    "question",
    ["how many people bought jazz",  # names neither
     "how many customers bought jazz",  # the shared member table names both
     "how many buyers and listeners bought jazz",  # names both
     "how many listenership buyersclub bought jazz"],  # only inside other words: whole words count
)  # fmt: skip
async def test_a_question_naming_none_or_both_stays_ambiguous(question: str) -> None:
    route, trace = _Route(_two_entities()), TraceCollector()
    outcome = await _ask(_both_shape(route), question, trace=trace)
    assert outcome.response is None and outcome.recognised and route.calls == []
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.status == "ambiguous" and sorted(step.detail["entities"]) == ["customer", "listener"]


async def test_one_answering_entity_needs_no_subject_word() -> None:
    route, trace = _Route(_body(True)), TraceCollector()
    outcome = await _ask(_both_shape(route), "how many people bought jazz", trace=trace)
    assert outcome.response is not None and [call["entity"] for call in route.calls] == ["customer"]
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert "chosenBy" not in step.detail


async def test_the_entity_of_the_listed_noun_answers_when_another_is_named_only_in_a_prepositional_phrase() -> None:
    # "buyers" is what is listed; "listeners" only orders them. The old reading named both and gave up.
    route, trace = _Route(_two_entities()), TraceCollector()
    outcome = await _ask(
        _both_shape(route, ["buyers"]), "list buyers who bought jazz in order of listeners", trace=trace
    )
    assert outcome.response is not None and [call["entity"] for call in route.calls] == ["customer"]
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.detail["chosenBy"] == "subject"


async def test_a_subject_and_a_table_word_naming_different_entities_stay_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coa_serve.tier1 import governed_route

    def names(
        question: str,
        view: MatcherView,
        *,
        by: str = "subject",
        language: str | None = None,
        others: bool = False,
        listed: object = None,
    ) -> bool:
        return not others and (by == "subject") == (
            view.entity == "listener"
        )  # subject names listener, table names customer

    monkeypatch.setattr(governed_route, "names_entity", names)
    route, trace = _Route(_two_entities()), TraceCollector()
    outcome = await _ask(_both_shape(route), "how many people bought jazz", trace=trace)
    assert outcome.response is None and outcome.recognised and route.calls == []
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.status == "ambiguous"


def _space_view(subject: list[str], table: str) -> MatcherView:
    space = MemberSpace(source_table=table, member_key="m.id", subject=tuple(subject))
    definition = MetricDefinition(metric_id="m", name="m", description="", data_source_id="s",
                                  fragment=FragmentMetric(name="m"), member_space=space)  # fmt: skip
    values = MappingValueResolver(known={})
    return MatcherView(entity="e", backend="sql", data_source_id="s", definitions=(definition,), values=values,
                       segments={}, dimension_segments={}, dimensions={})  # fmt: skip


@pytest.mark.parametrize(
    ("question", "named"),
    [("Give me shoppers who bought jazz", True), ("How many SHOPPER accounts", False),  # a modifier, not the noun
     ("the shopper's jazz albums", False), ("How many customers bought rap?", True),  # the table, up to inflection
     ("a customer who bought rap", True), ("shopper-friendly stores", False),  # one compound word
     ("shopping trips", False), ("people who bought rap", False),
     ("List shoppers in order of signup date", True), ("number of shoppers per country", True),
     ("what is the total number of customers in the us", True)],
)  # fmt: skip
def test_a_question_names_an_entity_by_the_noun_it_counts_or_lists(question: str, named: bool) -> None:
    view = _space_view(["shopper"], "graph.customers")
    assert (names_entity(question, view) or names_entity(question, view, by="table")) is named


def _entity(name: str, subject: list[str], table: str) -> MatcherView:
    from dataclasses import replace

    return replace(_space_view(subject, table), entity=name)


def _choice(question: str, *views: MatcherView) -> str | None:
    from coa_serve.tier1.governed_route import choose_entity

    chosen = choose_entity(question, [(v, {}, "") for v in views], "en")
    return chosen[0][0][0].entity if chosen is not None else None


@pytest.mark.parametrize(
    "question",
    ["how many orders customers placed", "number of orders customers placed",
     "can you tell me how many orders customers placed"],
)  # fmt: skip
def test_a_compound_the_parser_makes_of_two_entities_stays_ambiguous(question: str) -> None:
    # spaCy reads "orders customers" as one compound with head "customers": the head names customers, "orders"
    # in its phrase names the other entity, so neither is chosen.
    customer, order = _entity("customer", ["customer"], "shop.customers"), _entity("order", ["order"], "shop.orders")
    assert _choice(question, customer, order) is None


def _patrons() -> tuple[MatcherView, MatcherView]:
    """``patron`` and ``extended_patron``, each with its own member table."""
    return (
        _entity("patron", ["patrons"], "club.patrons"),
        _entity("extended_patron", ["extended patrons"], "club.extended_patrons"),
    )


# Whatever the case, spaCy reads these as one compound headed by the value ("patrons love comedy", head "comedy", with
# "patrons" a compound of "love"): the counted noun stands inside the phrase, not at its head.
CASE_FORMS = ["how many patrons love comedy", "How Many Patrons Love Comedy", "HOW MANY PATRONS LOVE COMEDY",
              "how many patrons love comedy.", "How many patrons love comedy?"]  # fmt: skip


@pytest.mark.parametrize("question", CASE_FORMS)
def test_choose_entity_head_names_none_falls_back_to_the_one_named_inside_the_phrase(question: str) -> None:
    from coa_serve.tier1.governed_route import choose_entity

    patron, extended = _patrons()
    for views in ((patron, extended), (extended, patron)):
        chosen = choose_entity(question, [(v, {}, "") for v in views], "en")
        assert chosen is not None and [c[0].entity for c in chosen[0]] == ["patron"], question
        assert chosen[1]["chosenBy"] in {"subject", "subject_other"}


def test_choose_entity_fallback_reports_it_chose_by_a_noun_inside_the_phrase() -> None:
    from coa_serve.tier1.governed_route import choose_entity

    chosen = choose_entity("how many patrons love comedy", [(v, {}, "") for v in _patrons()], "en")
    assert chosen is not None and chosen[1] == {"chosenBy": "subject_other"}


@pytest.mark.parametrize("question", CASE_FORMS)
def test_choose_entity_fallback_naming_both_stays_ambiguous(question: str) -> None:
    # Both entities' member table is the patrons table: the noun inside the phrase names both.
    both = _entity("patron", ["patrons"], "club.patrons"), _entity("guest", ["guests"], "club.patrons")
    assert _choice(question, *both) is None


@pytest.mark.parametrize("question", CASE_FORMS)
def test_choose_entity_fallback_naming_neither_stays_ambiguous(question: str) -> None:
    guest, visitor = _entity("guest", ["guests"], "club.guests"), _entity("visitor", [], "club.visitors")
    assert _choice(question, guest, visitor) is None


@pytest.mark.parametrize(
    "question",
    ["HOW MANY SUBSCRIBER MEMBERS LOVE MYSTERY", "How Many Subscriber Members Love Mystery"],
)
def test_choose_entity_fallback_with_two_entities_inside_the_phrase_stays_ambiguous(question: str) -> None:
    # Head "mystery"; "subscriber" and "members" both stand inside its phrase and name different entities.
    member, subscriber = _entity("member", ["members"], "club.members"), _entity("subscriber", [], "club.subscribers")
    assert _choice(question, member, subscriber) is None


@pytest.mark.parametrize(
    "question",
    ["how many customers/orders", "how many customers / orders", "how many customers and/or orders",
     "how many customers or orders", "how many customers and orders"],
)  # fmt: skip
def test_two_nouns_joined_in_the_counted_phrase_name_neither_entity(question: str) -> None:
    # The parser makes one side the head ("customers/orders": head "orders"); the other noun must still count.
    customer, order = _entity("customer", ["customer"], "shop.customers"), _entity("order", ["order"], "shop.orders")
    assert _choice(question, customer, order) is None


def test_two_nouns_joined_by_a_slash_that_name_one_entity_still_choose_it() -> None:
    customer = _entity("customer", ["customer", "client"], "shop.customers")
    assert _choice("how many customers/clients", customer, _entity("order", ["order"], "shop.orders")) == "customer"


@pytest.mark.parametrize(
    ("question", "entity"),
    [("customer count", "customer"), ("the customer count", "customer"), ("what is the customer count", "customer"),
     ("how many customer count", "customer"), ("order total", "order"), ("the order total", "order"),
     ("a set of orders", "order")],
)  # fmt: skip
def test_the_noun_a_count_or_container_word_modifies_is_the_listed_noun(question: str, entity: str) -> None:
    customer, order = _entity("customer", ["customer"], "shop.customers"), _entity("order", ["order"], "shop.orders")
    assert _choice(question, customer, order) == entity


def test_a_stray_word_in_a_sort_phrase_names_no_entity_but_a_subject_listed_does() -> None:
    order = _entity("order", [], "shop.orders")
    customer = _entity("customer", ["client"], "shop.customers")
    assert _choice("list clients in order of signup date", customer, order) == "customer"
    assert _choice("list clients in order of signup date", _entity("customer", [], "shop.customers"), order) is None


@pytest.mark.parametrize(
    ("question", "entity"),
    [("how many customers placed orders", "customer"), ("how many orders were placed", "order"),
     ("List customers in order of signup date", "customer")],
)  # fmt: skip
def test_the_entity_of_the_listed_noun_is_chosen_when_no_other_entity_is_in_its_phrase(
    question: str, entity: str
) -> None:
    customer, order = _entity("customer", ["customer"], "shop.customers"), _entity("order", ["order"], "shop.orders")
    assert _choice(question, customer, order) == entity


@pytest.mark.parametrize(
    "question",
    ["give me a list of orders", "list of orders", "a set of orders", "the total of orders", "count of orders"],
)
def test_a_container_noun_hands_the_listed_noun_on_to_what_follows_of(question: str) -> None:
    view = _space_view(["order"], "shop.orders")
    assert names_entity(question, view) and not names_entity(question, _space_view(["list"], "shop.lists"))


def test_a_multi_word_subject_is_named_with_its_last_word_inflected() -> None:
    view = _space_view(["gold member"], "loyalty")
    assert names_entity("How many Gold members bought jazz?", view)
    assert not names_entity("How many members bought jazz?", view)


def test_a_declared_subject_names_its_entity_and_a_table_word_beside_the_listed_noun_names_nothing() -> None:
    # "buyers who placed many orders": the listed noun is "buyers"; "orders" is only what they placed.
    customer, order = _space_view(["buyers"], "customers"), _space_view([], "orders")
    question = "buyers who placed many orders"
    assert names_entity(question, customer)
    assert not names_entity(question, order) and not names_entity(question, order, by="table")


def test_a_word_inside_a_prepositional_phrase_does_not_name_an_entity_by_its_subject() -> None:
    # "List customers in order of signup date" lists customers; "order" is only what they are sorted in.
    customer, order = _space_view([], "customers"), _space_view(["order"], "orders")
    question = "List customers in order of signup date"
    assert names_entity(question, customer, by="table")
    assert not names_entity(question, order) and not names_entity(question, order, by="table")


def test_a_table_name_is_split_into_words_and_a_compound_table_matches_its_phrase() -> None:
    view = _space_view([], "sales.customer_orders")
    assert names_entity("count the customer orders", view, by="table")
    assert names_entity("count the customer orders", _space_view([], "customerOrders"), by="table")
    assert not names_entity("count the orders", view, by="table")  # a bare "orders" is not the compound table
    assert not names_entity("count the customers", view, by="table")


def test_coordinated_listed_nouns_all_name_their_entities() -> None:
    both = "how many buyers and listeners bought jazz"
    assert names_entity(both, _space_view(["buyers"], "t")) and names_entity(both, _space_view(["listeners"], "t"))


@pytest.mark.parametrize(
    ("options", "setting", "bound"),
    [({"maxResults": 3}, "", 3), ({}, "", 10_000), ({"maxResults": 500}, "200", 200), ({}, "250", 250),
     ({"maxResults": 20_000}, "", 10_000),
     ({"maxResults": "3"}, "", 10_000), ({"maxResults": None}, "", 10_000), ({"maxResults": True}, "", 10_000),
     ({"maxResults": 0}, "", 10_000), ({"maxResults": -5}, "", 10_000), ({"maxResults": 2.5}, "", 10_000)],
)  # fmt: skip
def test_a_members_answer_asks_for_the_request_s_max_results_within_tier1_max_members(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, object], setting: str, bound: int
) -> None:
    monkeypatch.setenv("TIER1_MAX_MEMBERS", setting)
    assert member_page(options) == bound


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
async def test_a_members_question_sends_the_request_s_max_results_as_max_members(sql: bool) -> None:
    route = _Route(_body(sql))
    request = InvokeRequest(query="customers who bought jazz", namespace=NS, options={"maxResults": 3})
    await _tier1(route).resolve(request, TOKEN, TraceCollector())
    (call,) = route.calls
    assert (call["read"], call["maxMembers"]) == ("members", 3)


def _sql_members(count: int) -> dict:
    members = [{"kind": "SQL_KEY", "value": str(i)} for i in range(1, count + 1)]
    return {"status": "ok", "members": members, "answerExecutions": 1}


@pytest.mark.parametrize(
    ("spoken", "returned", "partial"),
    [("1 example", 1, True), ("1 example", 0, False), ("3 examples", 3, True), ("3 examples", 2, False)],
)
async def test_a_spoken_count_on_sql_asks_for_a_sample_and_only_a_full_sample_is_partial(
    spoken: str, returned: int, partial: bool
) -> None:
    route = _Route(_body(True), answer=_sql_members(returned))
    outcome = await _ask(_tier1(route), f"give me {spoken} of customers who bought jazz")
    (call,) = route.calls
    count = int(spoken.split()[0])
    assert (call["read"], call["maxMembers"], call["limit"]) == ("members", count, count)
    assert outcome.response is not None and outcome.response.result.partial is partial


async def test_an_older_metric_service_refusing_a_sample_is_named_in_the_log() -> None:
    from structlog.testing import capture_logs

    refused = {"status": "refused", "code": "unsupported_feature", "message": "not served: ['limit']"}
    route = _Route(_body(True), answer=refused)
    with capture_logs() as logs:
        outcome = await _ask(_tier1(route), "give me 1 example of customers who bought jazz")
    assert outcome.response is None
    (warning,) = [e for e in logs if e["event"] == "governed_members_sample_refused"]
    assert warning["log_level"] == "warning" and warning["limit"] == 1


@pytest.mark.parametrize(
    ("spoken", "asked", "qualifying"), [("1 example", 1, 3), ("2 examples", 2, 5), ("1 example", 1, 1)]
)
async def test_a_spoken_count_on_graph_reads_the_complete_set_and_answers_the_first_n(
    spoken: str, asked: int, qualifying: int
) -> None:
    # maxMembers bounds the graph engine's complete set: maxMembers=1 was refused row_limit when 2 or more qualified.
    route = _Route(_body(False), answer=_sql_members(qualifying))
    outcome = await _ask(_tier1(route), f"give me {spoken} of customers who bought jazz")
    (call,) = route.calls
    assert "limit" not in call and call["maxMembers"] == configured_max_members()
    complete = await _ask(_tier1(_Route(_body(False), answer=_sql_members(qualifying))), "customers who bought jazz")
    assert outcome.response is not None and complete.response is not None
    result, every = outcome.response.result, complete.response.result
    assert result.result_rows == every.result_rows[:asked]
    assert result.partial is (qualifying > asked)
    if result.partial:
        assert result.synthesized_answer == f"{asked} rows."


async def test_a_members_question_without_a_spoken_count_is_a_complete_read() -> None:
    route = _Route(_body(True), answer=_sql_members(3))
    outcome = await _ask(_tier1(route), "customers who bought jazz")
    (call,) = route.calls
    assert "limit" not in call
    assert outcome.response is not None and outcome.response.result.partial is False


_MEMBERS_QUERY = "SELECT DISTINCT ?member WHERE { GRAPH <urn:g:music> { ?member <urn:p:bought> <urn:genre:Jazz> } }"


def _members(*, partial: bool, query: str = _MEMBERS_QUERY + " LIMIT 4") -> dict:
    members = [{"kind": "rdf_iri", "value": f"urn:c:{i}"} for i in range(3)]
    return {"status": "ok", "read": "members", "members": members, "query": query} | (
        {"partial": True} if partial else {}
    )


async def _members_answer(sql: bool, answer: dict):
    route = _Route(_body(sql), answer=answer)
    request = InvokeRequest(query="customers who bought jazz", namespace=NS, options={"maxResults": 3})
    outcome = await _tier1(route).resolve(request, TOKEN, TraceCollector())
    assert outcome.response is not None
    return outcome.response.result


async def test_a_malformed_max_results_never_stops_a_count_question() -> None:
    route = _Route(_body(True))
    request = InvokeRequest(query="how many customers bought jazz", namespace=NS, options={"maxResults": "lots"})
    outcome = await _tier1(route).resolve(request, TOKEN, TraceCollector())
    assert outcome.response is not None and route.calls[0]["read"] == "count"


@pytest.mark.parametrize(
    ("cascade", "question"),
    [
        (True, "give me 2 examples of customers who bought jazz and give me 1 example of customers who bought rap"),
        (False, "give me 2 examples of the top customers who bought jazz"),
    ],
)
async def test_bounded_examples_decline_lossy_model_proposal(cascade: bool, question: str) -> None:
    route = _Route(_body(True))
    client = route_client(route, API)
    jazz = {"metric": "boughtGenre", "params": {"genre": "jazz"}}
    model = LLMMatcher(_Proposes({"conditions": [jazz], "read": "members"}))
    matcher = CascadeMatcher(SpacyMatcher(), model) if cascade else model
    outcome = await _ask(GovernedTier1(client, GovernedCatalogReader(client), matcher), question)
    assert outcome.response is None and route.calls == []


@pytest.mark.parametrize("question", ["how many jazz parents bought rap?", "how many jazz fans really bought rap?"])
async def test_unregistered_group_blocks_a_lossy_cascade_proposal(question: str) -> None:
    route = _Route(_body(True))
    client = route_client(route, API)
    proposed = {"conditions": [{"metric": "boughtGenre", "params": {"genre": "rap"}}], "read": "count"}
    matcher = CascadeMatcher(SpacyMatcher(), LLMMatcher(_Proposes(proposed)))
    outcome = await _ask(GovernedTier1(client, GovernedCatalogReader(client), matcher), question)
    assert outcome.response is None and route.calls == []


@pytest.mark.parametrize("question", ["which listeners bought jazz?", "which listeners and buyers bought jazz?"])
async def test_model_cannot_substitute_a_matchable_entity_for_the_named_one(question: str) -> None:
    body = _body(False)
    (customer,) = body["entities"]
    body["entities"].append(
        {**customer, "entityId": "listener", "name": "listener", "matching": {"subject": ["listeners"]}}
    )
    route = _Route(body)
    result = await _ask(_both_shape(route), question)
    assert result.response is None and route.calls == []


@pytest.mark.parametrize("remaining", [None, 4.0])
async def test_governed_question_uses_the_route_cap_or_the_remaining_budget(monkeypatch, remaining):
    monkeypatch.setenv("SERVE_TIER1_ROUTE_SECONDS", "90")
    route = _Route(_body(False))
    calls = []

    def transport(request):
        if request.method == "POST":
            calls.append((request.extensions["timeout"]["read"], request.headers.get(BUDGET_HEADER)))
        return route(request)

    client = route_client(transport, API)
    tier = GovernedTier1(client, GovernedCatalogReader(client), SpacyMatcher())
    request = InvokeRequest(query="how many customers bought jazz", namespace=NS)
    deadline = Deadline.from_budget(remaining) if remaining else None
    outcome = await tier.resolve(request, TOKEN, TraceCollector(), deadline=deadline)
    assert outcome.response is not None
    assert len(calls) == 1
    if remaining:
        assert 0 < calls[0][0] <= remaining
        assert int(calls[0][1]) > 0
        assert int(calls[0][1]) <= remaining * 1000
    else:
        assert calls[0] == (90.0, "90000")  # the route cap, which no deadline shortens


def _with_dimensions(question: str, *dimensions: dict) -> InvokeRequest:
    return InvokeRequest(query=question, namespace=NS, options={"dimensions": list(dimensions)})


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
async def test_a_callers_member_dimension_filters_the_governed_call_on_both_back_ends(sql: bool) -> None:
    # "how many customers bought jazz" with country = Canada answered every country at confidence 1.0.
    route = _Route(_body(sql))
    request = _with_dimensions("how many customers bought jazz", {"name": "country", "value": "Canada"})
    outcome = await _tier1(route).resolve(request, TOKEN, TraceCollector())
    assert outcome.response is not None
    (call,) = route.calls
    assert {"segment": "livesIn", "params": {"country": "Canada"}} in call["segments"]
    assert {"segment": "boughtGenre", "params": {"genre": "Jazz"}} in call["segments"]


@pytest.mark.parametrize("dimension", [{"name": "plan", "value": "gold"}, {"name": "country", "value": "Atlantis"}])
async def test_a_dimension_the_call_cannot_take_declines_governed_tier1(dimension: dict) -> None:
    route, trace = _Route(_body(True)), TraceCollector()
    request = _with_dimensions("how many customers bought jazz", dimension)
    outcome = await _tier1(route).resolve(request, TOKEN, trace)
    assert outcome.response is None and route.calls == []
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.status == "declined"


async def test_a_dimension_at_odds_with_the_question_declines_governed_tier1() -> None:
    route = _Route(_body(True))
    request = _with_dimensions("how many customers in the us bought jazz", {"name": "country", "value": "Canada"})
    outcome = await _tier1(route).resolve(request, TOKEN, TraceCollector())
    assert outcome.response is None and route.calls == []


async def test_a_governed_answer_a_model_read_reports_it_and_a_confidence_below_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An answer from the model matcher carried the same confidence 1.0 as one the rules read.
    monkeypatch.delenv("TIER1_LLM_MATCH_CONFIDENCE", raising=False)
    route = _Route(_body(True))
    outcome = await _ask(_both_shape(route), "how many customers bought jazz")
    result = outcome.response.result
    assert result.metadata["matcher"] == "llm" and result.confidence.score == 0.9
    assert "language model" in result.confidence.rationale
    monkeypatch.setenv("TIER1_LLM_MATCH_CONFIDENCE", "0.6")
    outcome = await _ask(_both_shape(_Route(_body(True))), "how many customers bought jazz")
    assert outcome.response.result.confidence.score == 0.6


@pytest.mark.parametrize("setting", ["1.0", "0", "-1", "high", "1.5"])
async def test_an_invalid_model_confidence_setting_keeps_the_default(
    monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    monkeypatch.setenv("TIER1_LLM_MATCH_CONFIDENCE", setting)
    outcome = await _ask(_both_shape(_Route(_body(True))), "how many customers bought jazz")
    assert outcome.response.result.confidence.score == 0.9


async def test_a_governed_answer_the_rules_read_says_so_and_keeps_confidence_one() -> None:
    outcome = await _ask(_tier1(_Route(_body(True))), "how many customers bought jazz")
    result = outcome.response.result
    assert result.metadata["matcher"] == "spacy" and result.confidence.score == 1.0


OUT_OF_BOUNDS = {"status": "refused", "code": "out_of_bounds", "answerExecutions": 0}


async def test_a_members_bound_an_older_metric_service_refuses_is_logged_as_a_version_mismatch() -> None:
    """Serve asks for up to 10,000 members; a metric service from before that refuses above 1,000 (out_of_bounds).

    The question still falls through, but the log says why, so a partial rollout is visible instead of silent.
    """
    from structlog.testing import capture_logs

    route = _Route(_body(True), answer=OUT_OF_BOUNDS)
    with capture_logs() as logs:
        outcome = await _ask(_tier1(route), "customers who bought jazz")
    assert outcome.response is None and outcome.recognised
    (call,) = route.calls
    assert call["read"] == "members" and call["maxMembers"] > 1000
    (warning,) = [e for e in logs if e["event"] == "governed_members_bound_refused"]
    assert warning["log_level"] == "warning" and warning["max_members"] == call["maxMembers"]
    assert "metric-service" in warning["hint"]


async def test_a_members_bound_within_the_old_cap_is_not_called_a_version_mismatch() -> None:
    from structlog.testing import capture_logs

    route = _Route(_body(True), answer=OUT_OF_BOUNDS)
    request = InvokeRequest(query="customers who bought jazz", namespace=NS, options={"maxResults": 3})
    with capture_logs() as logs:
        await _tier1(route).resolve(request, TOKEN, TraceCollector())
    assert not [e for e in logs if e["event"] == "governed_members_bound_refused"]


class _ShapesOnly:
    """A matcher that shapes the question only for the entity whose subject is ``subject``, as when the value is in
    that entity's catalog alone."""

    def __init__(self, subject: str, inner: object) -> None:
        self.subject, self.inner = subject, inner

    async def match(self, question: str, definitions: object, values: object, language: str) -> object:
        from coa_serve.tier1.matcher.base import MatchDecline

        subjects = {s for d in definitions if d.member_space is not None for s in d.member_space.subject}
        if self.subject not in subjects:
            return MatchDecline(reason="value not in this catalog")
        return await self.inner.match(question, definitions, values, language)


def _only_listeners_shape(route: _Route) -> GovernedTier1:
    client = route_client(route, API)
    jazz = {"metric": "boughtGenre", "params": {"genre": "jazz"}}
    inner = LLMMatcher(_Proposes({"conditions": [jazz], "read": "count"}))
    return GovernedTier1(client, GovernedCatalogReader(client), _ShapesOnly("listeners", inner))


async def test_one_shaping_entity_is_not_answered_for_a_question_that_names_another_entity() -> None:
    # Only the listener view shapes "bought jazz"; the question asks for buyers (the customer entity): answering
    # with listeners would answer a different question at full confidence.
    route, trace = _Route(_two_entities()), TraceCollector()
    outcome = await _ask(_only_listeners_shape(route), "how many buyers bought jazz", trace=trace)
    assert outcome.response is None and outcome.recognised and route.calls == []
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.status == "declined"
    assert "customer" in step.detail["reason"] and "listener" in step.detail["reason"]
    # The customer view's own reason for not shaping it stays in the trace beside the entity-noun one.
    assert "customer: value not in this catalog" in step.detail["reason"]


class _DeclinesWith:
    """A matcher that declines every view, each with the reason given for its subject."""

    def __init__(self, reasons: dict[str, str]) -> None:
        self.reasons = reasons

    async def match(self, question: str, definitions: object, values: object, language: str) -> object:
        from coa_serve.tier1.matcher.base import MatchDecline

        subjects = {s for d in definitions if d.member_space is not None for s in d.member_space.subject}
        return MatchDecline(reason=next(r for s, r in self.reasons.items() if s in subjects))


async def test_a_question_that_names_one_subject_is_ambiguous_when_that_subject_reads_it_two_ways() -> None:
    """Both entities declined, one as an ambiguity and one plainly; the question names the ambiguous one."""
    ambiguous = "'harbor' names a genre (genre_affinity) and a topic (topic_affinity); the question does not say which"
    for question, expected in (
        ("how many listeners bought harbor", "value_in_two_classes"),
        ("how many buyers bought harbor", None),
    ):
        route, trace = _Route(_two_entities()), TraceCollector()
        client = route_client(route, API)
        matcher = _DeclinesWith({"buyers": "unrecognised term 'x'", "listeners": ambiguous})
        outcome = await _ask(GovernedTier1(client, GovernedCatalogReader(client), matcher), question, trace=trace)
        (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
        assert (step.detail.get("ambiguity") or {}).get("code") == expected, question
        assert step.status == ("ambiguous" if expected else "declined"), question
        assert (outcome.ambiguity or {}).get("code") == expected, question


async def test_a_decline_keeps_every_entitys_own_reason_however_long_one_is() -> None:
    ambiguous = "'harbor' names a genre (genre_affinity) and a topic (topic_affinity); the question does not say which"
    route, trace = _Route(_two_entities()), TraceCollector()
    client = route_client(route, API)
    matcher = _DeclinesWith({"buyers": "x" * 900, "listeners": ambiguous})
    outcome = await _ask(GovernedTier1(client, GovernedCatalogReader(client), matcher), "jazz", trace=trace)
    assert outcome.response is None
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    # One entity's reason is an ambiguity and the other's is not, and no subject was asked for: the question as a
    # whole is not typed ambiguous (the other entity may be the one meant), but that entity's own match step is.
    assert step.status == "declined"
    assert "ambiguity" not in step.detail
    assert ambiguous in step.detail["reason"] and "x" * 100 in step.detail["reason"]
    # Each entity's match step is typed by its own reason: the ambiguous one ambiguous, the other declined.
    matches = {s.detail["entity"]: s for s in trace.steps if s.step == "t1.match"}
    assert sorted(s.status for s in matches.values()) == ["ambiguous", "declined"]
    (typed,) = [s for s in matches.values() if s.status == "ambiguous"]
    assert typed.detail["status"] == "ambiguous"
    assert typed.detail["ambiguity"] == {
        "code": "value_in_two_classes",
        "term": "harbor",
        "candidates": ["genre (genre_affinity)", "topic (topic_affinity)"],
    }
    assert outcome.ambiguity is None


@pytest.mark.parametrize("question", ["how many listeners bought jazz", "how many people bought jazz"])
async def test_one_shaping_entity_answers_a_question_naming_it_or_no_entity(question: str) -> None:
    route = _Route(_two_entities())
    outcome = await _ask(_only_listeners_shape(route), question)
    assert outcome.response is not None and [call["entity"] for call in route.calls] == ["listener"]


@pytest.mark.parametrize(
    "question",
    ["how many buyers and listeners bought jazz", "how many listeners and buyers bought jazz",
     "how many buyers/listeners bought jazz", "how many listeners or buyers bought jazz"],
)  # fmt: skip
async def test_one_shaping_entity_is_not_answered_when_another_entity_is_named_beside_it(question: str) -> None:
    # Only listeners shape the question, but it asks for buyers too: answering with listeners alone answers part of it.
    route, trace = _Route(_two_entities()), TraceCollector()
    outcome = await _ask(_only_listeners_shape(route), question, trace=trace)
    assert outcome.response is None and outcome.recognised and route.calls == []
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.status == "declined" and "customer" in step.detail["reason"]


async def test_one_shaping_entity_named_alone_in_a_longer_phrase_still_answers() -> None:
    route = _Route(_two_entities())
    outcome = await _ask(_only_listeners_shape(route), "list listeners who bought jazz in order of buyers")
    assert outcome.response is not None and [call["entity"] for call in route.calls] == ["listener"]


@pytest.mark.parametrize("question", ["what share of buyers bought jazz", "HOW MANY BUYERS BOUGHT JAZZ"])
async def test_another_entity_named_after_a_container_word_or_in_capitals_is_not_answered_with_this_one(
    question: str,
) -> None:
    route = _Route(_two_entities())
    outcome = await _ask(_only_listeners_shape(route), question)
    assert outcome.response is None and outcome.recognised and route.calls == []


def _four_entities(sql: bool = True) -> dict:
    """Four entities over one member dataset, so one question is tried against four views."""
    body = _body(sql)
    (customer,) = body["entities"]
    for name in ("listener", "subscriber", "member"):
        body["entities"].append({**customer, "entityId": name, "name": name})
    return body


class _CountingClient:
    """A metric client that counts catalog reads and read checks; the read takes a moment, as a cold Lambda does."""

    def __init__(self, body: dict, *, fail_first: int = 0, delay_s: float = 0.02) -> None:
        self.body, self.fail_first, self.delay_s = body, fail_first, delay_s
        self.reads = 0
        self.permit_checks = 0

    async def permits(self, namespace: str, authorization: str, profile: object = None) -> bool:
        self.permit_checks += 1
        return True

    async def catalog(self, namespace: str, authorization: str, timeout_s: float, profile: object = None):
        self.reads += 1
        await asyncio.sleep(self.delay_s)
        if self.reads <= self.fail_first:
            return 503, None
        return 200, self.body


async def test_one_catalog_read_serves_every_entity_s_view() -> None:
    client = _CountingClient(_four_entities())
    reader = GovernedCatalogReader(client)  # type: ignore[arg-type]
    views = await reader.views(NS, TOKEN, None)
    assert len(views) == 4 and client.reads == 1


async def test_concurrent_callers_share_one_catalog_read() -> None:
    client = _CountingClient(_four_entities())
    reader = GovernedCatalogReader(client)  # type: ignore[arg-type]
    results = await asyncio.gather(*(reader.views(NS, TOKEN, None) for _ in range(4)))
    assert client.reads == 1 and all(len(v) == 4 for v in results)


async def test_concurrent_callers_share_one_failed_read_and_retry_after_its_memory() -> None:
    client = _CountingClient(_four_entities(), fail_first=1)
    reader = GovernedCatalogReader(client)  # type: ignore[arg-type]
    results = await asyncio.gather(*(reader.views(NS, TOKEN, None) for _ in range(3)))
    assert client.reads == 1 and results == [(), (), ()]
    assert await reader.views(NS, TOKEN, None) == () and client.reads == 1  # within the failure's memory
    reader._failed.clear()  # the failure's memory has run out
    assert len(await reader.views(NS, TOKEN, None)) == 4 and client.reads == 2


async def test_an_empty_catalog_read_says_why_it_gave_no_view() -> None:
    from coa_serve.tier1.governed_route import NO_SEGMENTS, UNREADABLE

    ok = _CountingClient(_four_entities())
    assert (await GovernedCatalogReader(ok).read(NS, TOKEN, None))[1] == ""  # type: ignore[arg-type]
    empty = _CountingClient({"entities": [], "segments": [], "metrics": [], "datasets": []})
    assert await GovernedCatalogReader(empty).read(NS, TOKEN, None) == ((), NO_SEGMENTS)  # type: ignore[arg-type]
    failing = _CountingClient(_four_entities(), fail_first=1)
    assert await GovernedCatalogReader(failing).read(NS, TOKEN, None) == ((), UNREADABLE)  # type: ignore[arg-type]


async def test_a_malformed_segment_document_costs_only_itself() -> None:
    """``{"segments": [5]}`` raised AttributeError out of the read: the bad document is skipped, the rest stand."""
    good = _four_entities()
    body = {**good, "segments": [5, ["x"], None, "abc", *good.get("segments", [])]}
    client = _CountingClient(body)
    views = await GovernedCatalogReader(client).views(NS, TOKEN, None)  # type: ignore[arg-type]
    assert len(views) == 4 and client.reads == 1


async def test_a_catalog_body_that_cannot_be_decoded_is_remembered_as_a_failed_read() -> None:
    """A body that cannot be decoded (``segments`` not a list) is no governed Tier 1 and is not re-read per request."""
    client = _CountingClient({**_four_entities(), "segments": 5})
    reader = GovernedCatalogReader(client)  # type: ignore[arg-type]
    from coa_serve.tier1.governed_route import UNREADABLE

    assert await reader.read(NS, TOKEN, None) == ((), UNREADABLE)
    assert await reader.views(NS, TOKEN, None) == () and client.reads == 1  # within the failure's memory
