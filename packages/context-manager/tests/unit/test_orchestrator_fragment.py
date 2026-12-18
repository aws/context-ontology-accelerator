# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Tier-1 fragment (composed-metric) path in the Orchestrator."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.constants import governed_envelope_graph
from coa_common.governed_model.store import EnvelopeStore
from coa_serve.clients.athena import AthenaQueryError
from coa_serve.clients.base import QueryResult
from coa_serve.exceptions import DataSourceUnavailableError, NoResultError
from coa_serve.models import InvokeRequest
from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.metric_resolver import MetricMatch, MetricResolver
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
)
from coa_serve.tier1.value_index import SqlValueIndex, StaticValueProvider
from coa_serve.tier1.values import MappingValueResolver
from coa_serve.tier2 import table_columns
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from tests.unit.test_orchestrator import _make_orchestrator

pytestmark = pytest.mark.unit

_SPACE = MemberSpace(
    source_table="members",
    member_key="m.id",
    dimensions={"country": "m.country"},
    subject=("members",),
)
_LISTENS = FragmentMetric(
    name="listens_to",
    joins=(Join("plays", "p", (JoinOn("p.mid", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("p.genre", Op.EQ, param="genre"),),
    parameters={"genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre")},
)
_DEF = MetricDefinition(
    metric_id="demo:listens_to",
    name="listens_to",
    namespace="demo",
    data_source_id="ds-music",
    source_table="members",
    fragment=_LISTENS,
    member_space=_SPACE,
)


def _fragment_orch(definitions=(_DEF,)):
    orch = _make_orchestrator(metric_found=False)
    orch._metric_resolver.fragment_definitions = MagicMock(return_value=list(definitions))
    orch._metric_resolver.exact_name_synonym_match = MagicMock(return_value=MetricMatch(found=False))
    orch._metric_resolver.is_fragment = MagicMock(return_value=False)
    orch._metric_resolver.fuzzy_match = MagicMock(return_value=MetricMatch(found=False))
    orch._value_provider = StaticValueProvider(MappingValueResolver({"jazz": "genre", "us": "country"}))
    orch._query_executor.execute.return_value = QueryResult(
        rows=[{"n": 7}], columns=["n"], row_count=1, truncated=False
    )
    return orch


@pytest.mark.asyncio
async def test_fragment_question_answers_at_tier1_with_composed_sql() -> None:
    orch = _fragment_orch()
    req = InvokeRequest(
        query="how many members in the us listen to jazz", namespace="demo", options={"includeDebugInfo": True}
    )
    resp = await orch.resolve(req)
    assert resp.result.tier == 1
    assert resp.result.result_rows == [{"n": 7}]
    sql = orch._query_executor.execute.call_args.args[0]
    assert ".country = 'us'" in sql and ".genre = 'jazz'" in sql
    assert orch._query_executor.execute.call_args.kwargs["data_source_id"] == "ds-music"
    orch._metric_resolver.match.assert_not_called()  # legacy path not consulted


@pytest.mark.asyncio
async def test_fragment_decline_falls_through_to_legacy() -> None:
    # "or" is a Tier-2 shape; the fragment path declines and the legacy match runs.
    orch = _fragment_orch()
    orch._metric_resolver.match.return_value = MetricMatch(found=False)
    await orch.resolve(InvokeRequest(query="members who listen to jazz or rock", namespace="demo"))
    orch._metric_resolver.match.assert_awaited()


@pytest.mark.asyncio
async def test_fragment_path_inert_without_value_resolver() -> None:
    orch = _fragment_orch()
    orch._value_provider = None
    orch._metric_resolver.match.return_value = MetricMatch(found=False)
    await orch.resolve(InvokeRequest(query="how many members listen to jazz", namespace="demo"))
    orch._metric_resolver.fragment_definitions.assert_not_called()
    orch._metric_resolver.match.assert_awaited()


@pytest.mark.asyncio
async def test_fragment_denied_when_touched_metric_not_allowed() -> None:
    """The fragment matcher is never shown a denied metric, so the question falls through, unanswered."""
    orch = _fragment_orch()
    req = InvokeRequest(
        query="how many members listen to jazz",
        namespace="demo",
        profile={"userId": "alice@example.com", "allowedMetrics": ["demo:something_else"]},
    )
    resp = await orch.resolve(req)
    assert resp.result.tier != 1
    orch._query_executor.execute.assert_not_called()


@pytest.mark.asyncio
async def test_fragment_allowed_when_touched_metric_allowed() -> None:
    orch = _fragment_orch()
    req = InvokeRequest(
        query="how many members listen to jazz",
        namespace="demo",
        profile={"userId": "alice@example.com", "allowedMetrics": ["demo:listens_to"]},
    )
    resp = await orch.resolve(req)
    assert resp.result.tier == 1


@pytest.mark.asyncio
async def test_restrictive_grant_with_no_governed_metric_falls_through() -> None:
    # "members in the us" uses only a member attribute — no governed metric to authorize.
    # Under a restrictive allowedMetrics grant it must not answer at the fragment path.
    orch = _fragment_orch()
    orch._metric_resolver.match.return_value = MetricMatch(found=False)
    req = InvokeRequest(
        query="how many members in the us",
        namespace="demo",
        profile={"userId": "alice@example.com", "allowedMetrics": ["demo:listens_to"]},
    )
    await orch.resolve(req)
    orch._metric_resolver.match.assert_awaited()  # fell through to legacy


@pytest.mark.asyncio
async def test_fragment_resolve_error_falls_through_not_500(monkeypatch) -> None:
    from coa_serve.tier1 import fragment_serve

    def boom(*_a, **_k):
        raise RuntimeError("bug")

    monkeypatch.setattr(fragment_serve, "resolve_or_decline", boom)
    orch = _fragment_orch()
    orch._metric_resolver.match.return_value = MetricMatch(found=False)
    await orch.resolve(InvokeRequest(query="how many members listen to jazz", namespace="demo"))
    orch._metric_resolver.match.assert_awaited()


@pytest.mark.asyncio
async def test_exact_legacy_match_wins_over_fragments() -> None:
    orch = _fragment_orch()
    orch._metric_resolver.exact_name_synonym_match.return_value = MetricMatch(
        found=True, metric_id="demo:members", metric_name="members"
    )
    orch._metric_resolver.match.return_value = MetricMatch(found=False)
    await orch.resolve(InvokeRequest(query="how many members listen to jazz", namespace="demo"))
    orch._metric_resolver.match.assert_awaited()  # legacy path answered, fragment path skipped


def _second_space_def() -> MetricDefinition:
    # Same entity class ("genre") over a DIFFERENT member table + data source.
    space = MemberSpace(source_table="listeners", member_key="l.id", subject=("members",))
    frag = FragmentMetric(
        name="streams_genre",
        joins=(Join("streams", "s", (JoinOn("s.lid", "l.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("s.genre", Op.EQ, param="genre"),),
        parameters={"genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre")},
    )
    return MetricDefinition(
        metric_id="demo:streams_genre",
        name="streams_genre",
        namespace="demo",
        data_source_id="ds-other",
        source_table="listeners",
        fragment=frag,
        member_space=space,
    )


@pytest.mark.asyncio
async def test_question_shaped_by_two_member_spaces_declines() -> None:
    orch = _fragment_orch(definitions=(_DEF, _second_space_def()))
    orch._metric_resolver.match.return_value = MetricMatch(found=False)
    # No predicate verb: "jazz" binds by class in BOTH member spaces → ambiguous.
    await orch.resolve(InvokeRequest(query="how many jazz members", namespace="demo"))
    orch._query_executor.execute.assert_not_called()  # never run against a guessed table/source
    orch._metric_resolver.match.assert_awaited()


@pytest.mark.asyncio
async def test_each_group_runs_on_its_own_source() -> None:
    orch = _fragment_orch(definitions=(_DEF, _second_space_def()))
    # "in the us" only exists on the first space's dimensions → only that group shapes it.
    await orch.resolve(InvokeRequest(query="how many members in the us", namespace="demo"))
    assert orch._query_executor.execute.call_args.kwargs["data_source_id"] == "ds-music"
    assert "FROM members" in orch._query_executor.execute.call_args.args[0]


# Same contract as legacy Tier 1: an execution failure is a terminal 502, not a fall-through. A composed query the
# engine refuses as written (COLUMN_NOT_FOUND) is the system's own output: falling through would hide a composer
# defect behind an ungoverned answer, so it fails visibly, exactly as an outage does.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(RuntimeError("engine said no"), id="an-execution-failure"),
        pytest.param(
            AthenaQueryError("Athena query FAILED: COLUMN_NOT_FOUND: line 1:8: Column 'm.genre' cannot be resolved"),
            id="a-composed-query-that-fails-engine-analysis",
        ),
    ],
)
async def test_an_execution_failure_is_terminal_like_a_legacy_metric(error: Exception) -> None:
    orch = _fragment_orch()
    orch._metric_resolver.match.return_value = MetricMatch(found=False)
    orch._query_executor.execute.side_effect = error
    with pytest.raises(DataSourceUnavailableError) as raised:
        await orch.resolve(InvokeRequest(query="how many members listen to jazz", namespace="demo"))
    assert raised.value.status_code == 502
    orch._metric_resolver.match.assert_not_awaited()


@pytest.mark.asyncio
async def test_slow_fragment_resolution_times_out_and_falls_through(monkeypatch) -> None:
    import asyncio

    import coa_serve.orchestrator as orch_mod

    monkeypatch.setattr(orch_mod, "_FRAGMENT_RESOLVE_BUDGET_S", 0.05)
    orch = _fragment_orch()
    orch._metric_resolver.match.return_value = MetricMatch(found=False)

    class Slow:
        async def resolver_for(self, *_a):
            await asyncio.sleep(1)

    orch._value_provider = Slow()
    await orch.resolve(InvokeRequest(query="how many members listen to jazz", namespace="demo"))
    orch._query_executor.execute.assert_not_called()
    orch._metric_resolver.match.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tag", ["en", "en-US", None])
async def test_fragment_path_reads_english_namespaces(tag) -> None:
    from coa_common.label_language import LabelPreference
    from coa_serve.namespace_language import bind_label_preference

    bind_label_preference(LabelPreference(tag))
    try:
        orch = _fragment_orch()
        resp = await orch.resolve(InvokeRequest(query="how many members in the us listen to jazz", namespace="demo"))
        assert resp.result.tier == 1
    finally:
        bind_label_preference(LabelPreference.untagged_first())


@pytest.mark.asyncio
async def test_fragment_path_declines_for_a_namespace_language_without_a_lexicon() -> None:
    # A Japanese namespace has no lexicon yet: the English one must not read its questions.
    from coa_common.label_language import LabelPreference
    from coa_serve.namespace_language import bind_label_preference

    bind_label_preference(LabelPreference("ja"))
    try:
        orch = _fragment_orch()
        orch._metric_resolver.match.return_value = MetricMatch(found=False)
        await orch.resolve(InvokeRequest(query="how many members in the us listen to jazz", namespace="demo"))
        orch._query_executor.execute.assert_not_called()
        orch._metric_resolver.match.assert_awaited()  # fell through to the legacy path
    finally:
        bind_label_preference(LabelPreference.untagged_first())


@pytest.mark.asyncio
async def test_fragment_path_loads_the_namespace_before_reading_its_metrics() -> None:
    # Regression (live demo): the fragment path read a stale snapshot, so the first question
    # after metrics were created declined. It must ask the resolver to load the namespace first.
    orch = _fragment_orch()
    calls: list[str] = []
    orch._metric_resolver.ensure_namespace_loaded.side_effect = lambda ns: calls.append(f"load:{ns}")
    orch._metric_resolver.fragment_definitions.side_effect = lambda ns: calls.append(f"read:{ns}") or [_DEF]
    resp = await orch.resolve(InvokeRequest(query="how many members in the us listen to jazz", namespace="demo"))
    assert resp.result.tier == 1
    assert calls[:2] == ["load:demo", "read:demo"]


@pytest.mark.asyncio
async def test_fragment_path_uses_the_configured_matcher_mode() -> None:
    # The orchestrator depends on the Matcher contract only: an LLM-mode matcher (here a stub
    # model behind the real LLM matcher) answers through the same composer and executor.
    from coa_serve.clients.base import ConverseResult
    from coa_serve.tier1.matcher import get_matcher

    class _LLM:
        async def converse(self, prompt: str, **kw) -> ConverseResult:
            intent = {"conditions": [{"metric": "listens_to", "params": {"genre": "jazz"}}], "read": "count"}
            return ConverseResult(text=json.dumps(intent))

    orch = _fragment_orch()
    orch._fragment_matcher = get_matcher("llm", llm=_LLM())
    resp = await orch.resolve(InvokeRequest(query="how many members listen to jazz", namespace="demo"))
    assert resp.result.tier == 1
    assert ".genre = 'jazz'" in orch._query_executor.execute.call_args.args[0]


@pytest.mark.asyncio
async def test_groups_resolve_concurrently_within_one_budget(monkeypatch) -> None:
    # A slow matcher mode (an LLM call per group) must cost one call's time, not one per group:
    # three groups x 0.3 s fit a 0.6 s budget only when they run concurrently.
    import asyncio

    import coa_serve.orchestrator as orch_mod
    from coa_serve.tier1.matcher import MatchDecline
    from coa_serve.tier1.matcher.spacy import SpacyMatcher

    monkeypatch.setattr(orch_mod, "_FRAGMENT_RESOLVE_BUDGET_S", 0.6)
    third = _second_space_def()
    third = MetricDefinition(**{**third.__dict__, "metric_id": "demo:third", "data_source_id": "ds-third"})
    question = "how many members in the us listen to jazz"
    values = MappingValueResolver({"jazz": "genre", "us": "country"})
    shaped = await SpacyMatcher().match(question, [_DEF], values, "en")  # outside the budget

    class SlowMatcher:
        async def match(self, question, definitions, values, language):
            await asyncio.sleep(0.3)
            return shaped if definitions[0].data_source_id == "ds-music" else MatchDecline("not this group")

    orch = _fragment_orch(definitions=(_DEF, _second_space_def(), third))
    orch._fragment_matcher = SlowMatcher()
    resp = await orch.resolve(InvokeRequest(query=question, namespace="demo"))
    assert resp.result.tier == 1
    assert orch._query_executor.execute.call_args.kwargs["data_source_id"] == "ds-music"


class _DecliningMatcher:
    """A matcher mode that recognises a metric but declines the question."""

    def __init__(self, metrics: tuple[str, ...]) -> None:
        self.metrics = metrics

    async def match(self, question, definitions, values, language):
        from coa_serve.tier1.matcher import MatchDecline

        return MatchDecline("part of the question is not expressible: 'last week'", metrics=self.metrics)


def _declining_orch(metrics: tuple[str, ...]):
    orch, parts = _make_orchestrator(metric_found=False, return_parts=True)
    orch._metric_resolver.fragment_definitions = MagicMock(return_value=[_DEF])
    orch._metric_resolver.exact_name_synonym_match = MagicMock(return_value=MetricMatch(found=False))
    orch._metric_resolver.is_fragment = MagicMock(return_value=False)
    orch._value_provider = StaticValueProvider(MappingValueResolver({"jazz": "genre"}))
    orch._fragment_matcher = _DecliningMatcher(metrics)
    return orch, parts


@pytest.mark.asyncio
async def test_a_fragment_decline_forwards_the_recognised_definition_to_tier2() -> None:
    # Declined, but not totally: Tier 2 gets the governed definition Tier 1 recognised.
    orch, parts = _declining_orch(("listens_to",))
    await orch.resolve(InvokeRequest(query="members who listened to jazz last week", namespace="demo"))
    context = parts["strategy_resolve"].await_args.args[2]
    declined = context.declined_metric
    assert declined is not None and declined.match_source == "fragment"
    assert declined.metric_name == "listens_to" and declined.data_source_id == "ds-music"
    assert "FROM plays p WHERE p.mid = m.id AND p.genre = :genre" in declined.sql_template
    assert "last week" in declined.unhandled_qualifier
    assert "GOVERNED METRIC DEFINITIONS" in declined.prompt_block


@pytest.mark.asyncio
async def test_a_fragment_decline_with_nothing_recognised_forwards_nothing() -> None:
    orch, parts = _declining_orch(())
    await orch.resolve(InvokeRequest(query="members who listened to jazz last week", namespace="demo"))
    assert parts["strategy_resolve"].await_args.args[2].declined_metric is None


@pytest.mark.asyncio
async def test_a_fragment_decline_never_forwards_a_metric_the_grant_denies() -> None:
    # allowedMetrics excludes the recognised metric: its definition must not reach Tier 2.
    orch, parts = _declining_orch(("listens_to",))
    request = InvokeRequest(query="members who listened to jazz last week", namespace="demo")
    response, context = await orch._run_tier1_fragment(
        request.query, "demo", {"allowedMetrics": ["demo:other"]}, {}, MagicMock(), None, None
    )
    assert response is None and context is None
    _, allowed = await orch._run_tier1_fragment(
        request.query, "demo", {"allowedMetrics": ["demo:listens_to"]}, {}, MagicMock(), None, None
    )
    assert allowed is not None and allowed.metric_id == "demo:listens_to"


# --- SOLID review fixes (2026-10-24) -------------------------------------------------------------


@pytest.mark.parametrize(
    "grant,allowed",
    [(None, True), ([], False), (["demo:listens_to"], True), (["listens_to"], True), (["other"], False)],
)
def test_one_grant_rule_for_executing_and_for_forwarding(grant, allowed) -> None:
    # Absent grant = no constraint; an explicitly empty one permits nothing; id or name match.
    from coa_serve.orchestrator import _metric_allowed

    profile = {} if grant is None else {"allowedMetrics": grant}
    assert _metric_allowed(profile, "demo:listens_to", "listens_to") is allowed


@pytest.mark.asyncio
async def test_the_value_index_is_built_in_the_namespace_language() -> None:
    # The stored names must be folded in the language the question is read in.
    orch = _fragment_orch()
    seen: list[str] = []
    inner = orch._value_provider

    class Spy:
        async def resolver_for(self, namespace, definitions, profile, language="en"):
            seen.append(language)
            return await inner.resolver_for(namespace, definitions, profile, language)

    orch._value_provider = Spy()
    await orch.resolve(InvokeRequest(query="how many members listen to jazz", namespace="demo"))
    assert seen == ["en"]


@pytest.mark.asyncio
async def test_a_composed_query_that_is_not_run_says_so_in_the_trace() -> None:
    # The match step reads "success"; without a fall-through step the lower tier's answer would
    # look like Tier 1's. An execution failure stays terminal (502, above); a firewall error is
    # the soft miss that falls through, and no exception message reaches the trace.
    from coa_serve.step_ids import StepId
    from coa_serve.trace import TraceCollector

    orch = _fragment_orch()
    orch._firewall.evaluate = MagicMock(side_effect=RuntimeError("engine said no: arn:aws:secret"))
    trace = TraceCollector()
    response, context = await orch._run_tier1_fragment(
        "how many members listen to jazz", "demo", {}, {}, trace, None, None
    )
    assert response is None and context is None
    steps = [(s.step, s.status, s.detail) for s in trace.steps if s.step == StepId.T1_METRIC_MATCH]
    assert steps[-1][1] == "fragment_not_executed"
    assert steps[-1][2] == {"fallthrough": True}
    assert "arn:aws:secret" not in json.dumps([s.detail for s in trace.steps], default=str)


def _mixed_catalog(*metrics):
    orch = _fragment_orch()
    authorizer = MagicMock(wraps=NullCedarAuthorizer())
    authorizer.can_view_source.return_value = True
    orch._firewall = SQLFirewall(cedar_authorizer=authorizer)
    legacy = []
    for name in metrics:
        sql = f"SELECT SUM({name}) FROM orders"
        dimensions = []
        if name == "regional":
            sql += " WHERE region = :region"
            dimensions = ["region"]
        legacy.append(
            {
                "metric_id": f"demo:{name}",
                "namespace": "demo",
                "name": name,
                "synonyms": ["revenue"],
                "sql_template": sql,
                "dimensions": dimensions,
            }
        )
    fragment = {
        "metric_id": _DEF.metric_id,
        "namespace": "demo",
        "name": _DEF.name,
        "fragment": _LISTENS,
        "member_space": _SPACE,
        "data_source_id": _DEF.data_source_id,
    }
    orch._metric_resolver = MetricResolver(seed=[*legacy, fragment])
    return orch


@pytest.mark.parametrize(
    ("names", "query", "dimensions", "allowed", "expected"),
    [
        (("income",), "revenuee", {}, None, "SUM(income)"),
        (("regional",), "revenue by region", {"region": "West"}, None, "'West'"),
        (("gross", "net"), "revenue", {}, None, None),
        (("gross", "net"), "revenuee", {}, None, None),
        (("spendings", "spendingx"), "spendingz", {}, None, None),
        (("spendingx", "spendings"), "spendingz", {}, ["demo:spendings"], "SUM(spendings)"),
        (("net", "gross"), "revenuee", {}, None, None),
        (("gross", "net"), "revenuee", {}, ["demo:net"], "SUM(net)"),
        (("net", "gross"), "revenue", {}, None, None),
        (("gross", "net"), "revenue", {}, ["demo:net"], "SUM(net)"),
        (("net", "gross"), "revenue", {}, ["demo:net"], "SUM(net)"),
        (("gross", "net"), "revenue", {}, [], None),
    ],
)
async def test_mixed_catalog_previews_the_same_authorized_legacy_sql_as_execution(
    names, query, dimensions, allowed, expected
):
    orch = _mixed_catalog(*names)
    req = InvokeRequest(
        query=query,
        namespace="demo",
        profile={} if allowed is None else {"allowedMetrics": allowed},
        options={"tierOverride": 1, "includeDebugInfo": True, "dimensions": dimensions},
    )
    if expected:
        await orch.resolve(req)
        sql = orch._query_executor.execute.await_args.args[0]
        assert expected in sql
    else:
        with pytest.raises(NoResultError):
            await orch.resolve(req)
        orch._query_executor.execute.assert_not_awaited()
        sql = None
    orch._query_executor.execute.reset_mock()
    req.options["execute"] = False
    result = (await orch.resolve(req)).result
    assert result.query_used == sql and result.result_rows is None
    orch._query_executor.execute.assert_not_awaited()


@pytest.mark.parametrize("execute", [True, False], ids=["execute", "preview"])
@pytest.mark.parametrize(
    ("fragment", "allowed", "winner"),
    [
        (True, None, None),
        (True, ["demo:net"], "net"),
        (True, ["demo:gross", "demo:net"], "gross"),
        (True, ["demo:gross", "demo:net", "demo:topic"], None),
        (True, [], None),
        (False, None, "gross"),
        (False, ["demo:net"], "net"),
    ],
)
async def test_fuzzy_match_uses_the_catalog_returned_by_the_on_miss_refresh(execute, fragment, allowed, winner):
    from .test_metric_resolver import TestFragmentLoading
    from .test_metric_resolver_freshness import _binding

    orch = _mixed_catalog()
    rows = []
    for name in ("gross", "net"):
        row = _binding(f"SELECT SUM({name}) FROM orders", "demo", name)
        rows.append({**row, "aiContext": json.dumps({"synonyms": ["revenue"]})})
    if fragment:
        rows.append(
            {
                "name": "topic",
                "sourceTable": "members",
                "dataSourceId": "ds-1",
                "fragmentSpec": TestFragmentLoading._FRAGMENT_JSON,
                "g": rows[0]["g"],
            }
        )
    neptune = AsyncMock()
    neptune.query.side_effect = [[], rows]
    resolver = MetricResolver(neptune_client=neptune)
    await resolver.start()
    orch._metric_resolver = resolver
    req = InvokeRequest(
        query="revenuee",
        namespace="demo",
        profile={} if allowed is None else {"allowedMetrics": allowed},
        options={"tierOverride": 1, "includeDebugInfo": True, "execute": execute},
    )
    if execute and winner is None:
        with pytest.raises(NoResultError):
            await orch.resolve(req)
    else:
        result = (await orch.resolve(req)).result
        if winner is None:
            assert result.query_used is None
        else:
            assert f"SUM({winner})" in result.query_used
        if not execute:
            assert result.result_rows is None
    assert orch._query_executor.execute.await_count == int(execute and winner is not None)
    assert neptune.query.await_count == 2
    assert bool(resolver.fragment_definitions("demo")) is fragment


async def test_legacy_only_fuzzy_ties_keep_the_existing_first_match():
    orch = _mixed_catalog("gross", "net")
    orch._value_provider = None
    request = InvokeRequest(query="revenuee", namespace="demo", options={"tierOverride": 1, "includeDebugInfo": True})
    await orch.resolve(request)
    sql = orch._query_executor.execute.await_args.args[0]
    assert "SUM(gross)" in sql
    orch._query_executor.execute.reset_mock()
    request.options["execute"] = False
    assert (await orch.resolve(request)).result.query_used == sql
    orch._query_executor.execute.assert_not_awaited()


@pytest.mark.parametrize(
    ("query", "allowed", "expected"),
    [
        ("how many members listen to jazz", "demo:listens_to", True),
        ("how many members listen to jazz", "demo:other", False),
        ("how many members in the us", "demo:listens_to", False),
    ],
)
async def test_preview_mixed_catalog_fragment_grants(query, allowed, expected):
    orch = _mixed_catalog("income")
    req = InvokeRequest(
        query=query,
        namespace="demo",
        profile={"allowedMetrics": [allowed]},
        options={"tierOverride": 1, "includeDebugInfo": True, "execute": False},
    )
    result = (await orch.resolve(req)).result
    assert bool(result.query_used) is expected and result.result_rows is None
    orch._query_executor.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "refusal",
    [
        TimeoutError(),
        ValueError("provider failed"),
        MatchDecline("ambiguous", final=True),
        MatchDecline("unknown value", metrics=("listens_to",)),
    ],
)
async def test_mixed_catalog_keeps_fragment_refusals_ahead_of_fuzzy_legacy(refusal):
    orch = _mixed_catalog("income")
    if isinstance(refusal, Exception):
        orch._value_provider.preview_resolver_for = AsyncMock(side_effect=refusal)
    else:
        orch._fragment_matcher = AsyncMock()
        orch._fragment_matcher.match.return_value = refusal
    req = InvokeRequest(
        query="revenuee", namespace="demo", options={"tierOverride": 1, "execute": False, "includeDebugInfo": True}
    )
    result = (await orch.resolve(req)).result
    assert result.query_used is None and result.result_rows is None
    orch._query_executor.execute.assert_not_awaited()


# Main's fuzzy-tie regressions: a near-miss of a legacy metric's name or synonym still resolves.
def _published_fragment(
    *, name: str = "listens_to", source: str = "ds-music", table: str = "members", subject: str = "members"
) -> dict[str, str]:
    store = EnvelopeStore()
    key = ("demo", "metric", name)
    store.put(
        key,
        {
            "name": name,
            "measure": {
                "fragment": {
                    "dataSourceId": source,
                    "sourceTable": table,
                    "spec": {
                        "member_key": "m.id",
                        "subject": [subject],
                        "dimensions": {"country": "m.country"},
                        "joins": [
                            {
                                "table": "plays",
                                "alias": "p",
                                "on": [{"left": "p.mid", "right": "m.id"}],
                                "relationship": "one_to_many",
                            }
                        ],
                        "filters": [{"column": "p.genre", "op": "eq", "param": "genre"}],
                        "parameters": [{"name": "genre", "type": "entity", "entity_class": "genre"}],
                    },
                }
            },
        },
        1,
    )
    return {"envelope": store.raw(key), "g": governed_envelope_graph("demo")}


@pytest.mark.parametrize("permitted", [True, False])
async def test_first_question_after_full_refresh_then_publish(permitted: bool) -> None:
    neptune = AsyncMock()
    neptune.query.return_value = []
    resolver = MetricResolver(neptune_client=neptune, clock=lambda: 1000.0)
    await resolver._refresh_from_neptune()
    assert resolver.loaded and resolver.fragment_definitions("demo") == []

    # The write happens while the full-refresh cache is within its lookup TTL.
    neptune.query.return_value = [_published_fragment()]
    orch = _fragment_orch()
    orch._metric_resolver = resolver
    profile = {} if permitted else {"userId": "alice", "allowedMetrics": ["demo:another_metric"]}
    answer = await orch.resolve(
        InvokeRequest(query="how many members in the us listen to jazz", namespace="demo", profile=profile)
    )

    if permitted:
        assert answer.result.tier == 1
        orch._query_executor.execute.assert_awaited_once()
        sql = orch._query_executor.execute.await_args.args[0]
        assert ".genre = 'jazz'" in sql and ".country = 'us'" in sql
    else:
        assert answer.result.tier != 1
        orch._query_executor.execute.assert_not_awaited()
    # The legacy on-miss read already refreshed this namespace; composition must reuse it.
    assert neptune.query.await_count == 2


@pytest.mark.parametrize(("spoken", "max_results", "limit"), [(1, 99, 1), (25, 99, 25), (25, 3, 3)])
async def test_preview_spoken_examples_includes_the_effective_sql_limit(spoken, max_results, limit, scan_columns):
    # The denylisted table's scanned columns, so the firewall can check ``m.id``.
    scan_columns({"music.members": {"id", "country", "private_note"}})
    orch = _fragment_orch()
    authorizer = MagicMock(wraps=NullCedarAuthorizer())
    authorizer.can_view_source.return_value = True
    orch._firewall = SQLFirewall(cedar_authorizer=authorizer)
    profile = {"columnDenylist": {"members": ["private_note"]}}
    # The scope the serve handlers publish for every request: the firewall reads the
    # scanned columns from it, and on a running loop it will not load them itself.
    async with table_columns.request_columns_scope("demo", profile):
        response = await orch.resolve(
            InvokeRequest(
                query=f"give me {spoken} examples of members who listen to jazz",
                namespace="demo",
                profile=profile,
                options={"execute": False, "tierOverride": 1, "includeDebugInfo": True, "maxResults": max_results},
            )
        )
    assert response.result.query_used.split()[-2:] == ["LIMIT", str(limit)]
    assert "ORDER BY 1" in response.result.query_used
    assert response.result.result_rows is None
    orch._query_executor.execute.assert_not_awaited()


async def test_spoken_examples_order_and_bound_the_governed_member_query():
    orch = _fragment_orch()
    orch._query_executor.execute.return_value = QueryResult(
        rows=[{"id": 1}, {"id": 7}], columns=["id"], row_count=2, truncated=False
    )
    response = await orch.resolve(
        InvokeRequest(
            query="give me 2 examples of members who listen to jazz", namespace="demo", options={"maxResults": 1}
        )
    )
    assert response.result.tier == 1 and response.result.partial
    assert response.result.result_rows == [{"id": 1}]
    query = orch._query_executor.execute.call_args
    assert "ORDER BY 1" in query.args[0] and query.kwargs["max_rows"] == 2


@pytest.mark.parametrize(
    "question",
    [
        "give me 0 examples of members who listen to jazz",
        "give me 2 examples of how many members listen to jazz",
        "give me 2 examples of members who listen to jazz widgets",
    ],
)
async def test_explicit_examples_never_use_a_weaker_tier1_match(question):
    orch = _fragment_orch()
    response = await orch.resolve(InvokeRequest(query=question, namespace="demo"))
    assert response.result.tier != 1
    orch._query_executor.execute.assert_not_called()
    orch._metric_resolver.match.assert_not_called()


def _preview_with_schema(orch):
    authorizer = MagicMock(wraps=NullCedarAuthorizer())
    authorizer.can_view_source.return_value = True
    orch._firewall = SQLFirewall(cedar_authorizer=authorizer)


@pytest.mark.parametrize(
    ("query", "synonyms"),
    [
        ("revenue", ("revenue", "revenue")),
        ("revenuee", ("revenue", "revenue")),
        ("spendingz", ("spendings", "spendingx")),
    ],
)
@pytest.mark.parametrize("names", [("gross", "net"), ("net", "gross")])
@pytest.mark.parametrize("allowed", [None, ["demo:net"]])
async def test_mixed_catalog_legacy_ties_respect_ambiguity_and_grants(names, allowed, query, synonyms):
    orch = _fragment_orch()
    _preview_with_schema(orch)
    aliases = dict(zip(("gross", "net"), synonyms, strict=True))
    metrics = [
        {
            "metric_id": f"demo:{name}",
            "namespace": "demo",
            "name": name,
            "synonyms": [aliases[name]],
            "sql_template": f"SELECT SUM({name}) FROM orders",
        }
        for name in names
    ]
    fragment = {
        "metric_id": _DEF.metric_id,
        "namespace": "demo",
        "name": _DEF.name,
        "fragment": _LISTENS,
        "member_space": _SPACE,
        "data_source_id": _DEF.data_source_id,
    }
    orch._metric_resolver = MetricResolver(seed=[*metrics, fragment])
    request = InvokeRequest(
        query=query,
        namespace="demo",
        profile={"allowedMetrics": allowed} if allowed is not None else {},
        options={"includeDebugInfo": True, "tierOverride": 1},
    )
    if allowed is None:
        with pytest.raises(NoResultError):
            await orch.resolve(request)
    else:
        await orch.resolve(request)
    calls = orch._query_executor.execute.await_args_list
    expected = calls[0].args[0] if calls else None
    assert len(calls) == (0 if allowed is None else 1)
    if expected:
        assert "SUM(net)" in expected
    orch._query_executor.execute.reset_mock()
    request.options["execute"] = False
    preview = await orch.resolve(request)
    assert preview.result.query_used == expected
    orch._query_executor.execute.assert_not_awaited()


@pytest.mark.parametrize("names", [("gross", "net"), ("net", "gross")])
async def test_legacy_only_fuzzy_tie_keeps_the_first_match(names):
    orch = _fragment_orch()
    _preview_with_schema(orch)
    orch._metric_resolver = MetricResolver(
        seed=[
            {
                "metric_id": f"demo:{name}",
                "namespace": "demo",
                "name": name,
                "synonyms": ["revenue"],
                "sql_template": f"SELECT SUM({name}) FROM orders",
            }
            for name in names
        ]
    )
    request = InvokeRequest(query="revenuee", namespace="demo", options={"tierOverride": 1, "includeDebugInfo": True})
    await orch.resolve(request)
    sql = orch._query_executor.execute.await_args.args[0]
    assert f"SUM({names[0]})" in sql
    orch._query_executor.execute.reset_mock()
    request.options["execute"] = False
    assert (await orch.resolve(request)).result.query_used == sql
    orch._query_executor.execute.assert_not_awaited()


@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize("names", [("gross", "net"), ("net", "gross")])
@pytest.mark.parametrize(
    ("publish_fragment", "allowed", "winner"),
    [
        (True, None, None),
        (True, ["gross", "net"], "first"),
        (True, ["net", "listens_to"], "net"),
        (True, [], None),
        (False, None, "first"),
    ],
)
async def test_fuzzy_ties_use_the_granted_catalog_loaded_by_the_lookup(
    preview, names, publish_fragment, allowed, winner
):
    from .test_metric_resolver_freshness import _binding

    neptune = AsyncMock()
    neptune.query.return_value = []
    resolver = MetricResolver(neptune_client=neptune, clock=lambda: 1000.0)
    await resolver._refresh_from_neptune()
    rows = [
        _binding(f"SELECT SUM({name}) FROM orders", "demo", name) | {"aiContext": '{"synonyms":["revenue"]}'}
        for name in names
    ]
    neptune.query.return_value = rows + ([_published_fragment()] if publish_fragment else [])
    orch = _fragment_orch()
    _preview_with_schema(orch)
    orch._metric_resolver = resolver
    request = InvokeRequest(
        query="revenuee",
        namespace="demo",
        profile={"allowedMetrics": allowed} if allowed is not None else {},
        options={"execute": not preview, "tierOverride": 1, "includeDebugInfo": True},
    )
    for _ in range(2):  # First lookup, then the identical warm snapshot.
        orch._query_executor.execute.reset_mock()
        if winner is None and not preview:
            with pytest.raises(NoResultError):
                await orch.resolve(request)
        else:
            response = await orch.resolve(request)
            selected = names[0] if winner == "first" else winner
            assert response.result.query_used == (f"SELECT SUM({selected}) FROM orders" if selected else None)
        assert orch._query_executor.execute.await_count == int(not preview and winner is not None)
    assert neptune.query.await_count == 2


# Main's grant regressions: what a denied metric holds is neither read nor named in a decline.
def _declined_detail(trace: MagicMock) -> dict:
    steps = [c for c in trace.record.call_args_list if c.args[1] == "fragment_declined"]
    assert len(steps) == 1
    return steps[0].kwargs["detail"]


_BOUGHT = FragmentMetric(
    name="bought",
    joins=(Join("purchases", "b", (JoinOn("b.mid", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("b.category", Op.EQ, param="category"),),
    parameters={"category": MetricParameter("category", ParamType.ENTITY, entity_class="category")},
)
_BOUGHT_DEF = MetricDefinition(
    metric_id="demo:bought",
    name="bought",
    namespace="demo",
    data_source_id="ds-music",
    source_table="members",
    fragment=_BOUGHT,
    member_space=_SPACE,
)
# Each value column's stored values: genre on plays, category on purchases, country on members.
_STORED = {"plays": ["jazz", "rock"], "purchases": ["kayak", "tent"], "members": ["us", "uk"]}


def _grant_orch(max_values: int = 5000) -> tuple[object, list[str]]:
    """Two fragment metrics on one member space, served by a real SqlValueIndex over fixed columns."""
    reads: list[str] = []

    async def run_sql(sql: str, namespace: str, data_source_id: str, profile: dict) -> list[dict]:
        reads.append(sql)
        table = sql.split(" FROM ", 1)[1].split()[0]
        return [{"v": v} for v in _STORED[table]]

    orch = _fragment_orch(definitions=(_DEF, _BOUGHT_DEF))
    orch._value_provider = SqlValueIndex(run_sql, max_values=max_values)
    return orch, reads


async def _declined(query: str, profile: dict, max_values: int = 5000) -> tuple[dict, list[str], object]:
    orch, reads = _grant_orch(max_values)
    trace = MagicMock()
    response, _ = await orch._run_tier1_fragment(query, "demo", profile, {}, trace, None, None)
    assert response is None
    return _declined_detail(trace), reads, orch


async def test_a_value_only_a_denied_metric_holds_declines_like_a_made_up_word() -> None:
    """Recognition must not reveal that a value of a denied metric's column exists."""
    profile = {"allowedMetrics": ["demo:listens_to"]}
    held, held_reads, held_orch = await _declined("members who like kayak", profile)
    made_up, made_up_reads, made_up_orch = await _declined("members who like zzyzx", profile)
    assert held["reason"] == made_up["reason"].replace("zzyzx", "kayak")
    assert {**held, "reason": ""} == {**made_up, "reason": ""}
    assert held_reads == made_up_reads  # the same value reads, so no extra work betrays it
    held_orch._query_executor.execute.assert_not_called()
    made_up_orch._query_executor.execute.assert_not_called()


async def test_the_value_index_reads_only_the_columns_of_permitted_metrics() -> None:
    _, reads, _ = await _declined("members who like zzyzx", {"allowedMetrics": ["demo:listens_to"]})
    assert not any("purchases" in sql for sql in reads)
    assert any("plays" in sql for sql in reads) and any("members" in sql for sql in reads)


async def test_a_capped_class_only_a_denied_metric_uses_is_not_named() -> None:
    detail, _, _ = await _declined("members who like zzyzx", {"allowedMetrics": ["demo:listens_to"]}, max_values=1)
    assert detail["valueIndexCapped"] == ["country", "genre"]
    assert "category" not in detail["reason"] and "genre" not in detail["reason"]


@pytest.mark.parametrize("fuzzy_available", [True, False], ids=["fuzzy", "no-fuzzy"])
async def test_a_misspelt_fragment_synonym_still_reaches_the_llm_fallback(fuzzy_available, monkeypatch) -> None:
    """A governed fragment is matched exactly: a near miss of its synonym is no Tier 1 match.

    The legacy fuzzy fall-through must neither answer it nor close the deterministic stages, so the model fallback
    still reads the question, exactly as if there were no fuzzy matching at all.
    """
    from coa_serve.tier1.metric_types import Condition, Read, ResolvedCall

    from tests.unit.test_v1_hidden_metrics_serve import _RecordingLLM

    if not fuzzy_available:
        monkeypatch.setattr(MetricResolver, "fuzzy_match", lambda self, *a, **k: MetricMatch(found=False))
    seed = {
        "metric_id": _DEF.metric_id,
        "namespace": "demo",
        "name": _DEF.name,
        "fragment": _LISTENS,
        "member_space": _SPACE,
        "data_source_id": _DEF.data_source_id,
        "synonyms": ["listens to"],
    }
    orch = _fragment_orch()
    resolver = MetricResolver(seed=[seed])
    orch._metric_resolver = resolver
    assert not resolver.fuzzy_match("how many members listenss to jazz", "demo").found
    call = ResolvedCall(space=_SPACE, conditions=(Condition(_LISTENS, {"genre": "jazz"}),), read=Read.COUNT)
    llm = _RecordingLLM(call)
    orch._llm_fallback = llm
    await orch._run_tier1("how many members listenss to jazz", "demo", {}, {}, MagicMock())
    assert llm.seen == [("listens_to",)]


async def test_a_legacy_metric_near_miss_still_answers_beside_a_fragment() -> None:
    """Only the governed definitions are exact: a typo of a legacy metric's name still resolves it."""
    orch = _mixed_catalog("income")
    result = (await orch.resolve(InvokeRequest(query="incomee", namespace="demo", options={"tierOverride": 1}))).result
    assert result.tier == 1 and result.confidence.score < 1.0
    assert "Fuzzy metric near-match" in result.confidence.rationale
