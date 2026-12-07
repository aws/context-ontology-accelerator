# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""In serve, a metric the caller's ``allowedMetrics`` grant denies reads as one that does not exist.

Each test runs the question twice, once with the metric denied and once with no such metric, and asserts serve's
outcome and trace are the same.
The 403 a denied metric still gets when a resolver returns it anyway is test_orchestrator's backstop.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from coa_serve import structured_request
from coa_serve.exceptions import AccessDeniedError
from coa_serve.models import InvokeRequest
from coa_serve.tier1.graph.catalog import GraphCatalogReader
from coa_serve.tier1.graph.labels import GraphLabelReader
from coa_serve.tier1.graph.route import GraphTier1
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.llm.validation import GroundedMatcher
from coa_serve.tier1.metric_resolver import MetricMatch, MetricResolver
from coa_serve.tier1.metric_types import (
    Condition,
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Read,
    Relationship,
    ResolvedCall,
)
from coa_serve.trace import TraceCollector

from .conftest import SEED_METRICS_ALL
from .graph_tier1_fakes import API, CATALOG_BODY, NAMESPACE, TOKEN, FakeEndpoint, Route, client_cache, registry
from .test_graph_tier1_route import _answers
from .test_orchestrator_fragment import _DEF, _SPACE, _fragment_orch

pytestmark = pytest.mark.unit

_FOLLOWS = FragmentMetric(
    name="follows_artist",
    joins=(Join("follows", "f", (JoinOn("f.mid", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("f.artist", Op.EQ, param="artist"),),
    parameters={"artist": MetricParameter("artist", ParamType.ENTITY, entity_class="artist")},
)
_HIDDEN = MetricDefinition(
    metric_id="demo:follows_artist",
    name="follows_artist",
    namespace="demo",
    data_source_id="ds-music",
    source_table="members",
    fragment=_FOLLOWS,
    member_space=_SPACE,
)
GRANT = {"userId": "alice@example.com", "allowedMetrics": ["demo:listens_to"]}


def _steps(trace: MagicMock) -> list[tuple[object, ...]]:
    """What the trace recorded, without the elapsed milliseconds."""
    return [
        (c.args[0], c.args[1], json.dumps(c.kwargs.get("detail"), sort_keys=True)) for c in trace.record.call_args_list
    ]


class _EchoDecliner:
    """A matcher mode that declines, naming every metric it was given (as a real matcher's reason may).

    It records what it was given, as a model-backed matcher's prompt would show it.
    """

    def __init__(self) -> None:
        self.seen: list[tuple[str, ...]] = []

    async def match(self, question, definitions, values, language):
        names = tuple(sorted(d.name for d in definitions))
        self.seen.append(names)
        return MatchDecline(f"none of {', '.join(names)} shapes it", metrics=names)


async def _fragment(definitions: tuple[MetricDefinition, ...], question: str, profile: dict) -> tuple[object, ...]:
    orch = _fragment_orch(definitions)
    orch._fragment_matcher = _EchoDecliner()
    trace = MagicMock()
    response, context = await orch._run_tier1_fragment(question, "demo", profile, {}, trace, None, None)
    return response, context, _steps(trace)


_SOCCER = FragmentMetric(name="soccermoms", filters=(Filter("m.kind", Op.EQ, value="soccer"),))
_SOCCER_DEF = MetricDefinition(
    metric_id="demo:soccermoms",
    name="soccermoms",
    namespace="demo",
    data_source_id="ds-music",
    source_table="members",
    fragment=_SOCCER,
    member_space=_SPACE,
)


class _RecordingLLM:
    """A stand-in for the LLM matcher: records the definitions it is shown, and proposes one fixed call."""

    def __init__(self, proposal) -> None:
        self.proposal, self.seen = proposal, []

    async def match(self, question, definitions, values, language):
        self.seen.append(tuple(sorted(d.name for d in definitions)))
        return self.proposal


async def _run_fragment(definitions, question: str, profile: dict, llm=None) -> object:
    """The fragment path's outcome and trace, or "403"; with ``llm``, the LLM fallback's run."""
    orch = _fragment_orch(definitions)
    orch._llm_fallback = GroundedMatcher(llm) if llm is not None else None
    trace = MagicMock()
    try:
        response, context = await orch._run_tier1_fragment(
            question, "demo", profile, {}, trace, None, None, fallback=llm is not None
        )
    except AccessDeniedError:
        return "403"
    return response, context, _steps(trace)


class TestV1_1OnlyReadableDefinitionsAreShown:
    """The matcher runs once, over readable definitions only; the model-backed matcher
    is never shown a denied definition."""

    async def test_the_core_matcher_runs_once_over_the_readable_definitions(self):
        seen = {}
        for case, definitions in (("denied", (_DEF, _HIDDEN)), ("absent", (_DEF,))):
            orch = _fragment_orch(definitions)
            orch._fragment_matcher = matcher = _EchoDecliner()
            await orch._run_tier1_fragment(
                "how many members adore coldplay", "demo", GRANT, {}, MagicMock(), None, None
            )
            seen[case] = matcher.seen
        assert seen["denied"] == seen["absent"] == [("listens_to",)]

    async def test_an_llm_call_on_a_denied_valueless_metric_reads_as_a_missing_one(self):
        """Not a 403: the model's call names a metric the caller's group does not have, as if it were made up."""
        call = ResolvedCall(space=_SPACE, conditions=(Condition(_SOCCER),), read=Read.COUNT)
        question = "how many soccermoms are there"
        denied = await _run_fragment((_DEF, _SOCCER_DEF), question, GRANT, _RecordingLLM(call))
        absent = await _run_fragment((_DEF,), question, GRANT, _RecordingLLM(call))
        assert denied == absent != "403"


class TestFragmentDeclineIsAbsent:
    async def test_a_decline_reads_as_if_the_denied_metric_did_not_exist(self):
        question = "how many members adore coldplay"
        denied = await _fragment((_DEF, _HIDDEN), question, GRANT)
        absent = await _fragment((_DEF,), question, GRANT)
        assert denied == absent
        assert "follows_artist" not in json.dumps(denied, default=str)

    async def test_a_grant_that_denies_every_fragment_metric_reads_as_no_fragment_metrics(self):
        question = "how many members adore coldplay"
        denied = await _fragment((_HIDDEN,), question, GRANT)
        assert denied == (None, None, [])  # as a namespace with no fragment metrics: no step at all


def _resolver(*, without: str = "") -> MetricResolver:
    return MetricResolver(seed=[m for m in SEED_METRICS_ALL if m["name"] != without])


async def _legacy(resolver: MetricResolver, question: str, profile: dict) -> tuple[object, ...]:
    orch = _fragment_orch(())
    orch._metric_resolver = resolver
    trace = MagicMock()
    try:
        response, context = await orch._run_tier1_metric(question, "insurance", profile, {}, trace, None, None)
    except AccessDeniedError:
        return "403", None, _steps(trace)
    return (response.result.tier if response else None), context, _steps(trace)


class TestT4TheAmbiguityCountIsTheAbsentOne:
    QUESTION = "how many claims count and total_premium"
    GRANT = {"userId": "alice@example.com", "allowedMetrics": ["m-claims"]}

    async def test_the_resolver_matches_only_what_it_is_permitted(self):
        resolver = _resolver()
        full = await resolver.match(self.QUESTION, "insurance")
        readable = await resolver.match(self.QUESTION, "insurance", permitted=lambda d: d.metric_id == "m-claims")
        assert (full.match_count, readable.match_count, readable.metric_id) == (2, 1, "m-claims")

    async def test_a_denied_twin_neither_counts_nor_routes(self):
        denied = await _legacy(_resolver(), self.QUESTION, self.GRANT)
        absent = await _legacy(_resolver(without="total_premium"), self.QUESTION, self.GRANT)
        assert denied == absent
        assert "multi_metric_bypass" not in json.dumps(denied, default=str)


def _catalog_without(*names: str) -> dict:
    body = copy.deepcopy(CATALOG_BODY)
    body["segments"] = [s for s in body["segments"] if s["name"] not in names]
    return body


async def _graph(body: dict, question: str, profile: dict, answers: dict | None = None) -> tuple[object, ...]:
    route = Route(catalog=body, answers=_answers() if answers is None else answers)
    client = structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(route))
    labels = GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint()))
    graph = GraphTier1(client, GraphCatalogReader(client), labels)
    trace = TraceCollector()
    request = InvokeRequest(query=question, namespace=NAMESPACE, profile=profile)
    outcome = await graph.resolve(request, TOKEN, trace)
    (step,) = [s for s in trace.steps if s.step == "t1.graph_match"]
    return outcome.response is None, outcome.declined, step.status, step.detail, route.posted()


APPS = ("appAffinity", "appAffinityAtLeast")
FIXTURES = Path(__file__).resolve().parents[4] / "tests" / "unit" / "fixtures"
CATALOG_AND_CALLS = json.loads((FIXTURES / "t1a-catalog-and-calls.json").read_text())
GRANTED_CATALOGS = json.loads((FIXTURES / "t1a-granted-catalogs.json").read_text())["catalogs"]


class TestT6TheGraphCatalogIsTheReadableOne:
    @pytest.mark.parametrize(
        "question",
        [
            "How many households have a YouTube app affinity above 0.8?",
            "How many households have a TikTok app affinity above 0.8?",
            "How many households have a sports genre affinity above 0.5?",
        ],
        ids=["binds-a-denied-segment", "declines-on-a-denied-segment", "a-readable-segment"],
    )
    async def test_graph_tier1_reads_as_if_the_denied_segments_did_not_exist(self, question):
        allowed = [s["name"] for s in CATALOG_BODY["segments"] if s["name"] not in APPS]
        denied = await _graph(CATALOG_BODY, question, {"allowedMetrics": allowed})
        absent = await _graph(_catalog_without(*APPS), question, {"allowedMetrics": allowed})
        assert denied == absent

    @pytest.mark.parametrize(
        "item", CATALOG_AND_CALLS["questions"], ids=[q["question"] for q in CATALOG_AND_CALLS["questions"]]
    )
    async def test_a_metric_only_grant_s_catalog_lists_no_segment_so_a_value_question_declines(self, item):
        """Under a strict grant naming only the metric, the catalog metric-service serves lists none of its class's
        segments (t1a-granted-catalogs.json), so the question's value can't be bound: Graph Tier 1 declines and posts
        nothing, where the same question with no grant answers. Filtering by a value on a metric-only grant is a gap."""
        answers = {json.dumps(item["call"], sort_keys=True): (200, item["body"])}
        names = item["call"]["metrics"]
        granted = await _graph(GRANTED_CATALOGS[",".join(names)], item["question"], {"allowedMetrics": names}, answers)
        whole = await _graph(CATALOG_AND_CALLS["catalog"], item["question"], {}, answers)
        assert (granted[0], granted[2], granted[4]) == (True, "declined", [])
        assert whole[4] == [item["call"]]

    async def test_a_segment_read_only_inside_a_permitted_metric_is_not_evaluated_directly(self):
        """The grant lists only an aggregate metric, so a count on its segment declines without naming it."""
        metric = next(
            m["name"] for m in CATALOG_AND_CALLS["catalog"]["metrics"] if m["name"].startswith("app_affinity")
        )
        question = "How many households have a YouTube app affinity above 0.8?"
        answered, _, status, detail, posted = await _graph(
            CATALOG_AND_CALLS["catalog"], question, {"allowedMetrics": [metric]}
        )
        assert (answered, status, posted, detail["recognised"]) == (True, "declined", [], [])
        assert "appAffinity" not in json.dumps(detail)

    async def test_without_a_grant_the_catalog_is_whole(self):
        whole = await _graph(CATALOG_BODY, "How many households have a YouTube app affinity above 0.8?", {})
        assert whole[0] is False  # answered


class TestT2TheFragmentPathNeverBindsADeniedMetric:
    """The fragment matcher is shown readable definitions only, so a question naming a denied fragment
    metric reads as one naming a missing metric: no 403 at the fragment path, as at the legacy name match (T1)."""

    async def test_a_question_naming_a_denied_fragment_metric_reads_as_a_missing_one(self):
        question, grant = "how many members listen to jazz", {"allowedMetrics": []}
        denied = await _run_fragment((_DEF,), question, grant)
        absent = await _run_fragment((), question, grant)
        assert denied == absent == (None, None, [])


class TestStoredMetricOutsideTheGrantReadsAsMissing:
    """A question the legacy match reads as a hidden stored-statement metric, by its name, a synonym or a misspelling,
    reads as one naming a metric that does not exist: no 403, which would show that the metric exists."""

    GRANT = {"userId": "alice@example.com", "allowedMetrics": ["m-claims"]}

    @pytest.mark.parametrize(
        "question", ["what is the total premium", "premium amount", "show premium total", "total premum"]
    )
    async def test_a_hidden_metric_named_any_way_reads_as_a_missing_one(self, question):
        denied = await _legacy(_resolver(), question, self.GRANT)
        absent = await _legacy(_resolver(without="total_premium"), question, self.GRANT)
        assert denied == absent
        assert denied[0] != "403"

    async def test_a_permitted_metric_still_answers(self):
        grant = {"userId": "alice@example.com", "allowedMetrics": ["m-premium"]}
        assert (await _legacy(_resolver(), "what is the total premium", grant))[0] == 1


class TestHiddenStoredMetricPreservesTheFragmentPath:
    """An exact name of a stored-statement metric wins over composing an answer from fragments, but only a metric the
    caller may read: a hidden one's name leaves the fragment path as it is with no such metric."""

    QUESTION = "how many members in the us listen to jazz"
    GRANT = {"userId": "alice@example.com", "allowedMetrics": [_DEF.metric_id]}

    @staticmethod
    def _exact(found: bool):
        hidden = SimpleNamespace(metric_id="demo:jazz_listeners", name="jazz_listeners")

        def match(query, namespace, permitted=None):
            if not found or (permitted is not None and not permitted(hidden)):
                return MetricMatch(found=False)
            return MetricMatch(found=True, metric_id=hidden.metric_id, metric_name=hidden.name, match_count=1)

        return match

    async def _outcome(self, found: bool) -> tuple[object, ...]:
        orch = _fragment_orch((_DEF,))
        orch._metric_resolver.exact_name_synonym_match = self._exact(found)
        trace = MagicMock()
        response, context = await orch._run_tier1_fragment(self.QUESTION, "demo", self.GRANT, {}, trace, None, None)
        return (response.result.tier if response else None), context, _steps(trace)

    async def test_a_hidden_metrics_exact_name_reads_as_a_missing_one(self):
        denied, absent = await self._outcome(found=True), await self._outcome(found=False)
        assert denied == absent
        assert absent[0] == 1
