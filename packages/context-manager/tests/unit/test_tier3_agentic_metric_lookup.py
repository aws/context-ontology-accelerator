# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Governed metrics in deep reasoning: the shared Tier 1 run, ``metric_lookup`` and the first-pass fetch."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import pytest
import structlog
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID
from coa_serve.clients.base import QueryResult
from coa_serve.exceptions import AccessDeniedError, NamespaceScopeDeniedError
from coa_serve.orchestrator import Orchestrator
from coa_serve.tier1.governed import (
    MetricRunError,
    metric_allowed,
    metric_name_allowed,
    metric_sql,
    run_metric_sql,
)
from coa_serve.tier1.metric_resolver import MetricMatch, MetricResolver
from coa_serve.tier2.sql_firewall import FirewallResult, NamespaceSQLScopeError
from coa_serve.tier3.agentic.budget import AgenticBudgetConfig
from coa_serve.tier3.agentic.models import StopReason, SubQuestion
from coa_serve.tier3.agentic.retriever import AgenticRetriever
from coa_serve.tier3.agentic.tools.base import ToolResult
from coa_serve.tier3.agentic.tools.metric_tool import METRIC_LOOKUP_TOOL, MetricLookupTool
from coa_serve.tier3.agentic.tools.registry import ToolRegistry
from coa_serve.tier3.agentic.tools.structured_tool import NL_TO_SQL_TOOL
from coa_serve.tier3.synthesizer import SynthesisResult
from coa_serve.trace import TraceCollector

from .conftest import SEED_METRICS_ALL

pytestmark = pytest.mark.unit

NS = "finance"
_ROWS = [{"total_revenue": 1200}]


def _firewall(denied: bool = False, reason: str = "Table 'orders' not allowed") -> MagicMock:
    fw = MagicMock()
    fw.evaluate.side_effect = lambda sql, profile, namespace: FirewallResult(
        denied=denied, authorized_sql="" if denied else f"/* authorized */ {sql}", reason=reason if denied else None
    )
    return fw


def _executor(rows=None, error: Exception | None = None) -> MagicMock:
    ex = MagicMock()
    if error is not None:
        ex.execute = AsyncMock(side_effect=error)
    else:
        rows = _ROWS if rows is None else rows
        ex.execute = AsyncMock(
            return_value=QueryResult(
                rows=rows, columns=list(rows[0]) if rows else [], row_count=len(rows), truncated=False
            )
        )
    return ex


def _tool(*, firewall=None, executor=None, seed=None) -> MetricLookupTool:
    return MetricLookupTool(
        MetricResolver(seed=seed if seed is not None else SEED_METRICS_ALL),
        firewall=firewall or _firewall(),
        executor=executor or _executor(),
        timeout_seconds=30,
    )


def _match(**kw) -> MetricMatch:
    return MetricMatch(found=True, metric_id="m-1", metric_name="net_revenue", sql_template="SELECT 1", **kw)


# ── The shared Tier 1 run ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("profile", "allowed"),
    [
        (None, True),
        ({}, True),  # absent grant: no metric constraint
        ({"allowedMetrics": []}, False),  # empty grant: no metric
        ({"allowedMetrics": ["m-1"]}, True),  # by id
        ({"allowedMetrics": ["net_revenue"]}, True),  # by name
        ({"allowedMetrics": ["gross_revenue"]}, False),
    ],
)
def test_metric_allowed_reads_the_grant_as_tier_1_does(profile, allowed):
    assert metric_allowed(_match(), profile) is allowed
    assert metric_name_allowed("m-1", "net_revenue", profile) is allowed


def test_metric_sql_binds_dimensions_and_refuses_a_missing_one():
    match = _match(dimensions=["region"])
    match = MetricMatch(**{**match.__dict__, "sql_template": "SELECT SUM(x) FROM t WHERE r = {region}"})
    assert metric_sql(match, {"region": "West"}) == "SELECT SUM(x) FROM t WHERE r = 'West'"
    with pytest.raises(ValueError):
        metric_sql(match, {})
    assert metric_sql(_match(), {}) == "SELECT 1"


async def test_run_metric_sql_runs_the_authorized_sql_on_the_metrics_source():
    executor = _executor()
    run = await run_metric_sql(
        _match(data_source_id="ds-1"),
        "SELECT 1",
        profile={},
        namespace=NS,
        firewall=_firewall(),
        executor=executor,
        max_timeout_s=30,
        remaining_s=lambda: 12.7,
    )
    assert run.result is not None and run.result.rows == _ROWS and run.timeout_seconds == 12
    executor.execute.assert_awaited_once_with(
        "/* authorized */ SELECT 1", data_source_id="ds-1", namespace=NS, timeout_seconds=12
    )


async def test_run_metric_sql_does_not_execute_denied_or_out_of_time_sql():
    executor = _executor()
    denied = await run_metric_sql(
        _match(),
        "SELECT 1",
        profile={},
        namespace=NS,
        firewall=_firewall(denied=True),
        executor=executor,
        max_timeout_s=30,
    )
    skipped = await run_metric_sql(
        _match(),
        "SELECT 1",
        profile={},
        namespace=NS,
        firewall=_firewall(),
        executor=executor,
        max_timeout_s=30,
        remaining_s=lambda: 0.4,
    )
    assert denied.firewall.denied and denied.result is None
    assert skipped.skipped and skipped.result is None and skipped.remaining_s == 0.4
    executor.execute.assert_not_awaited()


async def test_run_metric_sql_says_which_stage_failed():
    fw = MagicMock()
    fw.evaluate.side_effect = RuntimeError("parse")
    with pytest.raises(MetricRunError) as fw_error:
        await run_metric_sql(
            _match(), "x", profile={}, namespace=NS, firewall=fw, executor=_executor(), max_timeout_s=5
        )
    with pytest.raises(MetricRunError) as ex_error:
        await run_metric_sql(
            _match(),
            "x",
            profile={},
            namespace=NS,
            firewall=_firewall(),
            executor=_executor(error=TimeoutError()),
            max_timeout_s=5,
        )
    assert fw_error.value.stage == "firewall" and isinstance(fw_error.value.__cause__, RuntimeError)
    assert ex_error.value.stage == "execute" and ex_error.value.timeout_seconds == 5


@pytest.mark.parametrize(("left", "timeout"), [(None, 30), (100.0, 30), (12.7, 12), (1.2, 1)])
async def test_run_metric_sql_fits_the_query_in_the_time_left(left, timeout):
    executor = _executor()
    run = await run_metric_sql(
        _match(),
        "x",
        profile={},
        namespace=NS,
        firewall=_firewall(),
        executor=executor,
        max_timeout_s=30,
        remaining_s=lambda: left,
    )
    assert run.timeout_seconds == timeout == executor.execute.call_args.kwargs["timeout_seconds"]


# ── metric_lookup ───────────────────────────────────────────────────────────────


async def test_the_catalogue_holds_only_the_metrics_the_grant_permits():
    tool = _tool()
    assert {m["name"] for m in await tool.catalogue(NS, None)} == {"total_revenue", "total_cost"}
    assert [m["name"] for m in await tool.catalogue(NS, {"allowedMetrics": ["m-cost"]})] == ["total_cost"]
    assert await tool.catalogue(NS, {"allowedMetrics": []}) == []


async def test_the_catalogue_loads_a_fresh_instance_before_listing():
    neptune = AsyncMock()
    neptune.query.return_value = [{"name": "total_claims", "namespace": "insurance", "description": "Claims filed"}]
    resolver = MetricResolver(neptune_client=neptune)  # not started: nothing loaded yet
    resolver._namespace_read_at["insurance"] = resolver._clock()  # read recently, so only the first load can fill it
    tool = MetricLookupTool(resolver, firewall=_firewall(), executor=_executor(), timeout_seconds=5)
    assert [m["name"] for m in await tool.catalogue("insurance", None)] == ["total_claims"]


async def test_the_catalogue_rereads_a_stale_namespace_before_listing():
    neptune = AsyncMock()
    neptune.query.return_value = []
    resolver = MetricResolver(neptune_client=neptune)
    await resolver.start()  # loaded, with nothing for the namespace
    resolver._full_refresh_at -= 10_000  # and long ago, so the namespace is stale
    graph = f"https://ontology-workbench.local/insurance/{quote(GOVERNED_METRICS_ONTOLOGY_ID, safe='')}"
    neptune.query.return_value = [{"name": "total_claims", "g": graph}]
    tool = MetricLookupTool(resolver, firewall=_firewall(), executor=_executor(), timeout_seconds=5)
    assert [m["name"] for m in await tool.catalogue("insurance", None)] == ["total_claims"]


class _BrokenResolver:
    async def list_loaded(self, namespace):
        raise RuntimeError("neptune down")

    async def match(self, query, namespace):
        raise RuntimeError("neptune down")


async def test_a_resolver_outage_never_fails_the_request():
    tool = MetricLookupTool(_BrokenResolver(), firewall=_firewall(), executor=_executor(), timeout_seconds=5)
    assert await tool.catalogue(NS, None) == []
    assert await tool.match_question("what is the revenue", NS, None) == ""
    result = await tool.invoke(namespace=NS, metric="total_revenue", profile={})
    assert result.rows == () and result.degraded_reason == "error"
    retriever, controller = _retriever(tool)
    await retriever.resolve("what is the revenue", NS, options={"prefetchMode": "assess"})
    assert METRIC_LOOKUP_TOOL in controller.excluded[0]


async def test_the_planner_sees_the_catalogue_in_the_tools_description_without_sql():
    tool = _tool()
    variant = tool.for_request(await tool.catalogue(NS, None))
    assert "- total_revenue: Total revenue across all channels" in variant.description
    assert "SELECT" not in variant.description
    assert tool.description != variant.description  # the registered tool is unchanged


async def test_lookup_runs_the_named_metric_with_the_callers_grant():
    firewall, executor = _firewall(), _executor()
    profile = {"userId": "u", "allowedMetrics": ["m-revenue"]}
    result = await _tool(firewall=firewall, executor=executor).invoke(
        namespace=NS, metric="total_revenue", profile=profile
    )
    assert result.rows == tuple(_ROWS)
    assert firewall.evaluate.call_args.args[1] is profile  # the caller's profile, not an empty one
    # The metric's SQL, as Tier 1 reports it; the firewall's authorized SQL is what ran.
    assert result.executed_queries[0].query == "SELECT SUM(amount) AS total_revenue FROM orders"
    assert executor.execute.call_args.args[0].startswith("/* authorized */ SELECT SUM(amount)")
    executor.execute.assert_awaited_once()
    assert executor.execute.call_args.kwargs["data_source_id"] == "ds-orders"


async def test_lookup_by_a_synonym_works_but_a_near_miss_or_a_qualified_name_does_not():
    tool = _tool()
    assert (await tool.invoke(namespace=NS, metric="sales total", profile={})).rows
    for name in ("total_revenu", "total_revenue by region", "", "made_up_metric"):
        result = await tool.invoke(namespace=NS, metric=name, profile={})
        assert result.rows == () and "metric" in result.detail


@pytest.mark.parametrize("profile", [{"allowedMetrics": []}, {"allowedMetrics": ["m-cost"]}])
async def test_a_metric_the_grant_hides_is_a_miss_as_in_tier_1(profile):
    # Tier 1 treats a hidden metric as absent; a 403 here would tell the caller it exists.
    executor = _executor()
    tool = _tool(executor=executor)
    for name in ("total_revenue", "sales total"):
        hidden = await tool.invoke(namespace=NS, metric=name, profile=profile)
        unknown = await tool.invoke(namespace=NS, metric="made_up_metric", profile=profile)
        assert hidden.rows == () and hidden.degraded_reason == unknown.degraded_reason
        assert hidden.detail == f"metric_lookup: no governed metric named {name!r}"
    executor.execute.assert_not_awaited()


async def test_a_permitted_metric_still_runs_under_a_restricted_grant():
    result = await _tool().invoke(namespace=NS, metric="total_cost", profile={"allowedMetrics": ["m-cost"]})
    assert result.rows == tuple(_ROWS)


async def test_the_grant_backstop_still_raises_if_a_hidden_metric_matched():
    resolver = MagicMock()
    resolver.match = AsyncMock(return_value=_match(match_source="name", match_count=1))
    tool = MetricLookupTool(resolver, firewall=_firewall(), executor=_executor(), timeout_seconds=30)
    with pytest.raises(AccessDeniedError):
        await tool.invoke(namespace=NS, metric="net_revenue", profile={"allowedMetrics": ["m-other"]})


async def test_a_firewall_denial_raises_and_nothing_runs():
    executor = _executor()
    with pytest.raises(AccessDeniedError):
        await _tool(firewall=_firewall(denied=True), executor=executor).invoke(
            namespace=NS, metric="total_revenue", profile={}
        )
    executor.execute.assert_not_awaited()


async def test_an_execution_failure_is_a_degraded_empty_result():
    result = await _tool(executor=_executor(error=RuntimeError("athena down"))).invoke(
        namespace=NS, metric="total_revenue", profile={}
    )
    assert result.rows == () and result.degraded_reason == "error"
    assert "RuntimeError" in result.detail and "athena down" not in result.detail


async def test_a_broken_executor_or_a_firewall_error_is_a_degraded_empty_result():
    broken = _executor()
    broken.execute = AsyncMock(return_value=None)
    fw = MagicMock()
    fw.evaluate.side_effect = RuntimeError("parse")
    for tool in (_tool(executor=broken), _tool(firewall=fw)):
        result = await tool.invoke(namespace=NS, metric="total_revenue", profile={})
        assert result.rows == () and result.degraded_reason == "error"


async def test_no_rows_and_no_sql_definition_are_plain_misses():
    empty = await _tool(executor=_executor(rows=[])).invoke(namespace=NS, metric="total_revenue", profile={})
    assert empty.rows == () and "0 rows" in empty.detail and not empty.degraded_reason
    assert empty.executed_queries  # the query ran; it found nothing
    seed = [{**SEED_METRICS_ALL[0], "sql_template": ""}]
    executor = _executor()
    no_sql = await _tool(seed=seed, executor=executor).invoke(namespace=NS, metric="total_revenue", profile={})
    assert "no SQL definition" in no_sql.detail
    executor.execute.assert_not_awaited()


def test_a_metric_without_a_description_is_listed_by_name_alone():
    description = _tool().for_request([{"name": "bare"}, {"name": "full", "description": "d"}]).description
    assert "- bare\n" in description and "- full: d" in description


def test_the_description_lists_at_most_30_metrics_with_short_lines():
    catalogue = [{"name": f"m{i}", "description": "x" * 500} for i in range(40)]
    lines = [ln for ln in _tool().for_request(catalogue).description.splitlines() if ln.startswith("- ")]
    assert len(lines) == 30 and all(len(ln) < 200 for ln in lines)


async def test_a_metric_that_needs_filter_values_points_to_nl_to_sql():
    seed = [{**SEED_METRICS_ALL[0], "sql_template": "SELECT SUM(amount) FROM orders WHERE region = {region}"}]
    executor = _executor()
    result = await _tool(seed=seed, executor=executor).invoke(namespace=NS, metric="total_revenue", profile={})
    assert result.rows == () and "nl_to_sql" in result.detail
    executor.execute.assert_not_awaited()


@pytest.mark.parametrize(
    ("question", "metric"),
    [
        ("total_revenue", "total_revenue"),
        ("what is the revenue", "total_revenue"),  # stop-words only left over
        ("revenue by region in Q3", ""),  # a qualifier the metric cannot express
        ("revenue and cost", ""),  # two metrics
        ("how many trucks", ""),  # none
    ],
)
async def test_match_question_applies_tier_1s_rule(question, metric):
    assert await _tool().match_question(question, NS, None) == metric


@pytest.mark.parametrize(
    ("profile", "metric"),
    [
        ({"allowedMetrics": ["m-cost"]}, ""),  # the grant hides total_revenue
        ({"allowedMetrics": []}, ""),
        ({"allowedMetrics": ["m-revenue"]}, "total_revenue"),
        ({"allowedMetrics": ["total_revenue"]}, "total_revenue"),
        ({}, "total_revenue"),  # no grant constraint
        (None, "total_revenue"),
    ],
)
async def test_match_question_matches_only_what_the_grant_permits(profile, metric):
    assert await _tool().match_question("what is the revenue", NS, profile) == metric


# A grant naming a metric only through its resolved current name (``_coa_metric_names``), as Tier 1 accepts.
_ALIAS_GRANT = {"allowedMetrics": ["env-revenue"], "_coa_metric_names": ["total_revenue"]}


async def test_a_grant_permitting_a_metric_only_by_its_resolved_name_is_honoured_as_in_tier_1():
    executor = _executor()
    tool = _tool(executor=executor)
    assert await tool.match_question("what is the revenue", NS, _ALIAS_GRANT) == "total_revenue"
    assert [m["name"] for m in await tool.catalogue(NS, _ALIAS_GRANT)] == ["total_revenue"]
    result = await tool.invoke(namespace=NS, metric="total_revenue", profile=_ALIAS_GRANT)
    assert result.rows == tuple(_ROWS)
    executor.execute.assert_awaited_once()


async def test_a_malformed_grant_permits_nothing_as_in_tier_1():
    profile = {"allowedMetrics": "m-revenue"}  # a string, not a list
    tool = _tool()
    assert await tool.match_question("what is the revenue", NS, profile) == ""
    assert await tool.catalogue(NS, profile) == []


# A second finance metric sharing the synonym "revenue", so "what is the revenue" matches two metrics.
_SEED_TWO_REVENUES = [
    *SEED_METRICS_ALL,
    {**SEED_METRICS_ALL[0], "metric_id": "m-net", "name": "net_revenue", "synonyms": ["revenue", "net sales"]},
]


@pytest.mark.parametrize(
    ("profile", "metric"),
    [
        (None, ""),  # ambiguous: two metrics match
        ({"allowedMetrics": ["m-revenue", "m-net"]}, ""),
        ({"allowedMetrics": ["m-net"]}, "net_revenue"),  # the grant hides the other: one match
        ({"allowedMetrics": ["env-net"], "_coa_metric_names": ["net_revenue"]}, "net_revenue"),
    ],
)
async def test_an_ambiguous_question_matches_the_one_metric_the_grant_leaves_as_tier_1_does(profile, metric):
    resolver = MetricResolver(seed=_SEED_TWO_REVENUES)
    tool = MetricLookupTool(resolver, firewall=_firewall(), executor=_executor(), timeout_seconds=30)
    assert await tool.match_question("what is the revenue", NS, profile) == metric
    tier1 = await Orchestrator._readable_match(
        SimpleNamespace(_metric_resolver=resolver, _value_provider=None), "what is the revenue", NS, profile or {}
    )
    assert (tier1.metric_name if tier1.found and tier1.match_count == 1 and not tier1.residual else "") == metric


# ── The retriever: offering the tool and the first-pass fetch ───────────────────


class _Controller:
    def __init__(self) -> None:
        self.excluded: list[frozenset] = []
        self.specs: list[list[dict]] = []

    async def run_one_loop(self, sub_question, ctx, registry, clock, queue, trace, *, namespace, **kw):
        excluded = kw.get("excluded_tools") or frozenset()
        self.excluded.append(excluded)
        self.specs.append(registry.specs(exclude=excluded))
        return StopReason.max_steps_reached

    async def assess(self, sub_question, ctx):
        return False, ""


class _Decomposer:
    async def decompose(self, query, trace=None):
        return [SubQuestion(text=query)]


class _Synth:
    async def synthesize(self, query, chunks, entities, **_):
        return SynthesisResult(answer="ok", confidence=0.8, duration_ms=1)


def _retriever(*tools) -> tuple[AgenticRetriever, _Controller]:
    reg = ToolRegistry()
    for tool in tools:
        reg.register(tool)
    controller = _Controller()
    retriever = AgenticRetriever(
        reg,
        controller,
        _Decomposer(),
        _Synth(),
        AgenticBudgetConfig(max_steps=2, time_budget_s=60.0),
        final_semantic_search=False,
    )
    return retriever, controller


async def test_the_tool_is_offered_with_the_catalogue_when_there_is_one():
    retriever, controller = _retriever(_tool())
    await retriever.resolve("q", NS, profile={"allowedMetrics": ["m-cost"]})
    spec = next(s for s in controller.specs[0] if s["name"] == METRIC_LOOKUP_TOOL)
    assert "- total_cost" in spec["description"] and "total_revenue" not in spec["description"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"profile": {"allowedMetrics": []}},  # nothing the grant permits
        {"has_structured_source": False},  # no database to run on
        {"exclude_tools": frozenset({METRIC_LOOKUP_TOOL})},
    ],
)
async def test_the_tool_is_withheld_with_nothing_to_name(kwargs):
    retriever, controller = _retriever(_tool())
    await retriever.resolve("q", NS, **kwargs)
    assert METRIC_LOOKUP_TOOL in controller.excluded[0]


async def test_the_first_pass_fetches_the_metric_tier_1_would_answer_with():
    executor = _executor()
    retriever, _ = _retriever(_tool(executor=executor))
    trace = TraceCollector()
    result = await retriever.resolve("what is the revenue", NS, trace=trace, options={"prefetchMode": "assess"})
    executor.execute.assert_awaited_once()
    assert [s.status for s in trace.steps if s.step == "prefetch_metric"] == ["success"]
    assert result is not None


@pytest.mark.parametrize(
    ("question", "options", "kwargs"),
    [
        ("revenue by region in Q3", {"prefetchMode": "assess"}, {}),  # Tier 1 would decline
        ("what is the revenue", {}, {}),  # no first pass
        ("what is the revenue", {"prefetchMode": "assess"}, {"exclude_tools": frozenset({METRIC_LOOKUP_TOOL})}),
    ],
)
async def test_the_first_pass_fetches_nothing_otherwise(question, options, kwargs):
    executor = _executor()
    retriever, _ = _retriever(_tool(executor=executor))
    trace = TraceCollector()
    await retriever.resolve(question, NS, trace=trace, options=options, **kwargs)
    executor.execute.assert_not_awaited()
    assert not [s for s in trace.steps if s.step == "prefetch_metric"]


@pytest.mark.parametrize("profile", [{"allowedMetrics": ["m-revenue"]}, _ALIAS_GRANT])
async def test_the_first_pass_fetches_a_metric_a_restricted_grant_permits(profile):
    sql = _FakeSql()
    executor = _executor()
    retriever, _ = _retriever(_tool(executor=executor), sql)
    trace = TraceCollector()
    await retriever.resolve("what is the revenue", NS, trace=trace, profile=profile, options={"prefetchMode": "assess"})
    executor.execute.assert_awaited_once()
    assert [s.status for s in trace.steps if s.step == "prefetch_metric"] == ["success"]
    sql.invoke.assert_not_awaited()


async def test_the_first_pass_leaves_a_dimension_filtered_question_to_the_sql_writer():
    executor = _executor()
    retriever, _ = _retriever(_tool(executor=executor))
    await retriever.resolve(
        "what is the revenue", NS, options={"prefetchMode": "assess", "dimensions": {"region": "West"}}
    )
    executor.execute.assert_not_awaited()


async def test_sql_outside_the_namespace_is_a_denial_as_in_tier_1():
    failure = RuntimeError("athena")
    failure.__cause__ = NamespaceSQLScopeError("other namespace")
    with pytest.raises(NamespaceScopeDeniedError):
        await _tool(executor=_executor(error=failure)).invoke(namespace=NS, metric="total_revenue", profile={})


async def test_a_denied_first_pass_metric_fails_the_request_as_tier_1_would():
    # A firewall denial of the metric's SQL is a 403, as in Tier 1; never a fall-through to nl_to_sql.
    retriever, _ = _retriever(_tool(firewall=_firewall(denied=True)))
    trace = TraceCollector()
    with pytest.raises(AccessDeniedError):
        await retriever.resolve("what is the revenue", NS, trace=trace, options={"prefetchMode": "assess"})
    assert [s.detail for s in trace.steps if s.step == "prefetch_metric"] == ["AccessDeniedError"]
    assert not [s for s in trace.steps if s.step == "prefetch_sql"]


@pytest.mark.parametrize("profile", [{"allowedMetrics": []}, {"allowedMetrics": ["m-cost"]}])
async def test_a_first_pass_question_naming_a_hidden_metric_is_no_match_and_no_denial(profile):
    # As in Tier 1 the hidden metric reads as absent: no metric fetch, no 403, and the SQL writer gets the question.
    sql = _FakeSql()
    executor = _executor()
    retriever, _ = _retriever(_tool(executor=executor), sql)
    trace = TraceCollector()
    await retriever.resolve("what is the revenue", NS, trace=trace, profile=profile, options={"prefetchMode": "assess"})
    executor.execute.assert_not_awaited()
    assert not [s for s in trace.steps if s.step == "prefetch_metric"]
    sql.invoke.assert_awaited_once()


class _FakeSql:
    """Minimal nl_to_sql stand-in: records whether the first pass invoked it."""

    def __init__(self) -> None:
        self.name = NL_TO_SQL_TOOL
        self.description = "fake sql writer"
        self.input_schema = {"query": "str"}
        self.output_schema = {"rows": "list"}
        self.invoke = AsyncMock(return_value=ToolResult(rows=({"total_revenue": 999},), detail="sql: 1 row"))


@pytest.mark.parametrize(
    ("question", "sql_runs"),
    [
        ("what is the revenue", False),  # a governed metric answers it: skip the SQL writer
        ("revenue by region in Q3", True),  # a qualifier the metric cannot express: SQL writer runs
    ],
)
async def test_the_first_pass_skips_the_sql_writer_when_a_metric_answers_the_question(question, sql_runs):
    # Tier 1's rule: a matched governed metric answers the whole question, so the first
    # pass must not also compute it with nl_to_sql — the two numbers could disagree, which
    # is the deep-reasoning / standard-mode mismatch this removes.
    sql = _FakeSql()
    retriever, _ = _retriever(_tool(), sql)
    await retriever.resolve(question, NS, options={"prefetchMode": "assess"})
    assert sql.invoke.await_count == (1 if sql_runs else 0)


async def test_a_failed_first_pass_metric_query_is_traced_as_an_error_and_degraded():
    retriever, _ = _retriever(_tool(executor=_executor(error=RuntimeError("athena down"))))
    trace = TraceCollector()
    with structlog.testing.capture_logs() as logs:
        result = await retriever.resolve("what is the revenue", NS, trace=trace, options={"prefetchMode": "assess"})
    assert [s.status for s in trace.steps if s.step == "prefetch_metric"] == ["degraded"]
    assert {"source": METRIC_LOOKUP_TOOL, "reason": "error"} in result.degraded_sources
    failure = next(log for log in logs if log["event"] == "metric_lookup_run_failed")
    assert failure["namespace"] == NS and failure["metric"] == "total_revenue" and failure["stage"] == "execute"


async def test_the_planner_can_call_the_tool_in_the_loop_and_its_rows_are_kept():
    class _CallsMetric(_Controller):
        async def run_one_loop(self, sub_question, ctx, registry, clock, queue, trace, *, namespace, **kw):
            await super().run_one_loop(sub_question, ctx, registry, clock, queue, trace, namespace=namespace, **kw)
            tool = registry.get(METRIC_LOOKUP_TOOL)
            self.description = tool.description  # the request's variant, with the catalogue
            ctx.add(await tool.invoke(namespace=namespace, metric="total_cost", **kw["tool_context"]))
            self.rows = list(ctx.rows)
            return StopReason.max_steps_reached

    executor = _executor(rows=[{"total_cost": 7}])
    controller = _CallsMetric()
    reg = ToolRegistry()
    reg.register(_tool(executor=executor))
    retriever = AgenticRetriever(
        reg,
        controller,
        _Decomposer(),
        _Synth(),
        AgenticBudgetConfig(max_steps=2, time_budget_s=60.0),
        final_semantic_search=False,
    )
    await retriever.resolve("q", NS)
    assert controller.rows == [{"total_cost": 7}]
    assert "- total_cost" in controller.description
    executor.execute.assert_awaited_once()


async def test_a_failed_first_pass_metric_is_recorded_and_the_request_continues():
    class _Broken(MetricLookupTool):
        async def invoke(self, **kwargs):
            raise RuntimeError("boom")

    tool = _Broken(MetricResolver(seed=SEED_METRICS_ALL), firewall=_firewall(), executor=_executor(), timeout_seconds=5)
    retriever, _ = _retriever(tool)
    trace = TraceCollector()
    await retriever.resolve("what is the revenue", NS, trace=trace, options={"prefetchMode": "assess"})
    assert [s.status for s in trace.steps if s.step == "prefetch_metric"] == ["error"]


# ── A metric Tier 1 declined for a qualifier ────────────────────────────────────


async def test_lookup_does_not_run_a_metric_tier_1_declined_for_a_qualifier():
    executor = _executor()
    tool = _tool(executor=executor)
    withheld = frozenset({"m-revenue"})
    result = await tool.invoke(namespace=NS, metric="total_revenue", profile={}, withheld_metrics=withheld)
    assert result.rows == () and "nl_to_sql" in result.detail
    executor.execute.assert_not_awaited()
    assert (await tool.invoke(namespace=NS, metric="total_cost", profile={}, withheld_metrics=withheld)).rows


async def test_the_planner_is_not_offered_a_metric_tier_1_declined_for_a_qualifier():
    class _CallsRevenue(_Controller):
        async def run_one_loop(self, sub_question, ctx, registry, clock, queue, trace, *, namespace, **kw):
            await super().run_one_loop(sub_question, ctx, registry, clock, queue, trace, namespace=namespace, **kw)
            tool = registry.get(METRIC_LOOKUP_TOOL)
            self.result = await tool.invoke(namespace=namespace, metric="total_revenue", **kw["tool_context"])
            return StopReason.max_steps_reached

    def _resolve_with(controller):
        reg = ToolRegistry()
        reg.register(_tool(executor=executor))
        return AgenticRetriever(
            reg,
            controller,
            _Decomposer(),
            _Synth(),
            AgenticBudgetConfig(max_steps=2, time_budget_s=60.0),
            final_semantic_search=False,
        )

    executor = _executor()
    declined = _CallsRevenue()
    await _resolve_with(declined).resolve("revenue last quarter", NS, withheld_metrics=frozenset({"m-revenue"}))
    spec = next(s for s in declined.specs[0] if s["name"] == METRIC_LOOKUP_TOOL)
    assert "- total_cost" in spec["description"] and "total_revenue" not in spec["description"]
    assert declined.result.rows == ()
    executor.execute.assert_not_awaited()

    normal = _CallsRevenue()
    await _resolve_with(normal).resolve("revenue", NS)
    spec = next(s for s in normal.specs[0] if s["name"] == METRIC_LOOKUP_TOOL)
    assert "- total_revenue" in spec["description"]
    assert normal.result.rows == tuple(_ROWS)


async def test_the_first_pass_does_not_fetch_a_metric_tier_1_declined_for_a_qualifier():
    # The first pass would run the metric this question names; withheld, it runs nothing
    # and the trace says why. The tool logs the refusal for operators.
    executor = _executor()
    retriever, _ = _retriever(_tool(executor=executor))
    trace = TraceCollector()
    with structlog.testing.capture_logs() as logs:
        await retriever.resolve(
            "what is the revenue",
            NS,
            trace=trace,
            options={"prefetchMode": "assess"},
            withheld_metrics=frozenset({"m-revenue"}),
        )
    executor.execute.assert_not_awaited()
    prefetch = [s for s in trace.steps if s.step == "prefetch_metric"]
    assert len(prefetch) == 1 and "nl_to_sql" in prefetch[0].detail
    gated = [s for s in trace.steps if s.step == "tools_gated"]
    assert any("m-revenue" in str(s.detail) for s in gated)
    withheld_log = [e for e in logs if e.get("event") == "metric_lookup_withheld_qualified"]
    assert [e["metric_id"] for e in withheld_log] == ["m-revenue"]


async def test_nothing_is_recorded_as_withheld_without_a_decline():
    retriever, _ = _retriever(_tool())
    trace = TraceCollector()
    await retriever.resolve("what is the revenue", NS, trace=trace, options={"prefetchMode": "assess"})
    assert not [s for s in trace.steps if s.step == "tools_gated"]
