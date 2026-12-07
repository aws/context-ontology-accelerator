# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The hybrid plan's live seams and its wiring into the orchestrator.

The split call, the SQL candidate source and the report reader are tested over
fakes; the orchestrator test routes a hybrid question end to end with fake Tier 2
rows, a fake document index and a fake probe model.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from coa_serve.clients.base import ConverseResult
from coa_serve.deadline import Deadline
from coa_serve.exceptions import AccessDeniedError
from coa_serve.tier3.hybrid import (
    AggregationKind,
    BedrockHybridSplitter,
    Candidate,
    HybridPlanDeps,
    HybridSplit,
    IndexedReportReader,
    SqlCandidateSource,
    parse_split,
)
from coa_serve.tier3.vector_retriever import ChunkResult
from coa_serve.trace import TraceCollector

from tests.unit import test_orchestrator_routing as routing

pytestmark = pytest.mark.unit


class _Index:
    """A namespace's chunk index: a key search matches a phrase inside the key, like the real one."""

    def __init__(self, docs: dict[str, str]) -> None:
        self.docs = docs
        self.calls = 0

    async def search_by_document_keys(self, query_text, keys, namespace, *, size=100):  # noqa: ARG002
        self.calls += 1
        return [
            ChunkResult(chunk_id=f"c-{name}", text=text, source_doc="aws:x", relevance_score=1.0, source_doc_name=name)
            for name, text in self.docs.items()
            if any(k.lower() in name.lower() for k in keys)
        ]


class _Screener:
    def __init__(self, *, block: str | None = None, fail: bool = False) -> None:
        self._block = block
        self._fail = fail

    async def ascreen_texts(self, texts):
        if self._fail:
            raise RuntimeError("guardrail down")
        return [SimpleNamespace(passed=self._block is None or self._block not in t) for t in texts]


class _ProbeLLM:
    """Answers the split call with ``split_reply`` and each probe with matched = 'MATCH' in the report."""

    def __init__(self, split_reply: str) -> None:
        self.split_reply = split_reply
        self.probes = 0

    async def converse(self, prompt, **kwargs) -> ConverseResult:
        if "Split the question" in prompt:
            return ConverseResult(text=self.split_reply)
        self.probes += 1
        return ConverseResult(text='{"matched": %s}' % ("true" if "MATCH" in kwargs["guard_content"] else "false"))


_SPLIT = (
    '{"sql_question": "List the event id and state of every fatal helicopter accident.", '
    '"condition": "a cause was spatial disorientation", "aggregation": "distinct_list", '
    '"field": "state", "threshold": 0}'
)


class TestParseSplit:
    def test_a_full_reply(self):
        split = parse_split(_SPLIT)
        assert split == HybridSplit(
            "List the event id and state of every fatal helicopter accident.",
            "a cause was spatial disorientation",
            AggregationKind.DISTINCT_LIST,
            "state",
            0,
        )

    @pytest.mark.parametrize(
        "reply",
        [
            "no json",
            '{"sql_question": "", "condition": "c", "aggregation": "count"}',
            '{"sql_question": "q", "condition": "", "aggregation": "count"}',
            '{"sql_question": "q", "condition": "c", "aggregation": "median"}',
            '{"sql_question": "q", "condition": "c", "aggregation": "distinct_list", "field": ""}',
        ],
    )
    def test_an_unusable_reply_is_none(self, reply):
        assert parse_split(reply) is None

    def test_a_count_needs_no_field_and_a_bad_threshold_is_zero(self):
        split = parse_split('{"sql_question": "q", "condition": "c", "aggregation": "count", "threshold": -2}')
        assert split is not None and split.field == "" and split.threshold == 0


class TestSplitter:
    async def test_the_question_is_the_guarded_content(self):
        llm = _ProbeLLM(_SPLIT)
        calls = []
        original = llm.converse

        async def spy(prompt, **kw):
            calls.append(kw)
            return await original(prompt, **kw)

        llm.converse = spy
        splitter = BedrockHybridSplitter(llm, guardrail_id="gr")
        assert await splitter.split("which states ...?", deadline=Deadline(budget_s=5)) is not None
        assert calls[0]["guard_content"].endswith("which states ...?")
        assert calls[0]["guardrail_id"] == "gr"

    async def test_a_blocked_or_failed_call_is_none(self):
        class _Blocked:
            async def converse(self, prompt, **kw):  # noqa: ARG002
                return ConverseResult(text=_SPLIT, guardrail_blocked=True)

        class _Raises:
            async def converse(self, prompt, **kw):  # noqa: ARG002
                raise RuntimeError("throttled")

        for llm in (_Blocked(), _Raises()):
            splitter = BedrockHybridSplitter(llm, guardrail_id="gr")
            assert await splitter.split("q", deadline=Deadline(budget_s=5)) is None

    async def test_a_guardrail_block_on_the_split_is_logged(self, monkeypatch):
        from coa_serve.tier3.hybrid import wiring

        class _Blocked:
            async def converse(self, prompt, **kw):  # noqa: ARG002
                return ConverseResult(text=_SPLIT, guardrail_blocked=True)

        events: list[str] = []
        monkeypatch.setattr(wiring.logger, "info", lambda event, **_: events.append(event))
        await BedrockHybridSplitter(_Blocked(), guardrail_id="gr").split("q", deadline=Deadline(budget_s=5))
        assert events == ["hybrid_split_guardrail_blocked"]

    def test_the_live_guardrail_id_wins_over_the_static_one(self):
        from coa_serve.tier3.hybrid.wiring import resolve_guardrail_id

        assert resolve_guardrail_id(lambda: "live", "static") == "live"
        assert resolve_guardrail_id(lambda: None, "static") == "static"
        assert resolve_guardrail_id(None, "static") == "static"


class TestReportReader:
    async def test_only_the_document_named_exactly_by_the_id_is_read(self):
        index = _Index({"E1.md": "report one", "E10.md": "report ten"})
        reader = IndexedReportReader(index, "ns")
        assert await reader.read("E1") == "report one"
        assert await reader.read("E2") is None

    async def test_a_screened_out_or_unscreenable_report_is_not_returned(self):
        index = _Index({"E1.md": "bad report", "E2.md": "good report"})
        reader = IndexedReportReader(index, "ns", screener=_Screener(block="bad"))
        assert await reader.read("E1") is None
        assert await reader.read("E2") == "good report"
        failing = IndexedReportReader(index, "ns", screener=_Screener(fail=True))
        assert await failing.read("E2") is None

    async def test_the_full_text_comes_from_the_read_tool_when_wired(self):
        index = _Index({"E1.md": "passage"})

        class _Tool:
            async def invoke(self, *, namespace, source_key, max_chars):  # noqa: ARG002
                return SimpleNamespace(chunks=[SimpleNamespace(text=f"full text of {source_key}")])

        reader = IndexedReportReader(index, "ns", read_tool=_Tool(), key_of=lambda c: f"docs/{c.source_doc_name}")
        assert await reader.read("E1") == "full text of docs/E1.md"
        assert reader.is_partial("E1") is False

    async def test_a_read_tool_window_with_more_text_is_partial(self):
        index = _Index({"E1.md": "passage"})

        class _Tool:
            async def invoke(self, *, namespace, source_key, max_chars):  # noqa: ARG002
                header = "[Source document k: characters 0-100 of 900; more text follows, read it with offset=100]"
                return SimpleNamespace(chunks=[SimpleNamespace(text=header + "\nfirst part")])

        reader = IndexedReportReader(index, "ns", read_tool=_Tool(), key_of=lambda c: f"docs/{c.source_doc_name}")
        await reader.read("E1")
        assert reader.is_partial("E1") is True

    async def test_fallback_passages_are_joined_in_document_order_and_marked_partial(self):
        class _Shuffled(_Index):
            async def search_by_document_keys(self, query_text, keys, namespace, *, size=100):  # noqa: ARG002
                return [
                    ChunkResult(
                        chunk_id=f"c{i}",
                        text=t,
                        source_doc="aws:x",
                        relevance_score=1.0,
                        source_doc_name="E1.md",
                        chunk_index=i,
                    )
                    for i, t in ((2, "third"), (0, "first"), (1, "second"))
                ]

        reader = IndexedReportReader(_Shuffled({}), "ns")
        assert await reader.read("E1") == "first\n\nsecond\n\nthird"
        assert reader.is_partial("E1") is True


class TestReportLookupFailure:
    async def test_a_failed_lookup_is_not_cached_and_is_flagged(self):
        class _Flaky(_Index):
            async def search_by_document_keys(self, query_text, keys, namespace, *, size=100):
                self.calls += 1
                if self.calls == 1:
                    raise TimeoutError("opensearch")
                return await super().search_by_document_keys(query_text, keys, namespace, size=size)

        index = _Flaky({"E1.md": "r"})
        reader = IndexedReportReader(index, "ns")
        assert await reader.has_document("E1") is False
        assert reader.lookup_failed is True
        # The next call looks again instead of returning the cached failure.
        assert await reader.has_document("E1") is True


class TestCandidateSource:
    async def test_the_report_id_column_is_found_by_lookup_and_rows_merge_per_record(self):
        index = _Index({"E1.md": "r", "E2.md": "r", "E3.md": "r"})
        rows = [
            {"state": "CA", "event_key": "E1"},
            {"state": "CA", "event_key": "E1"},
            {"state": "TX", "event_key": "E2"},
            {"state": "", "event_key": "E3"},
        ]

        async def run_sql(question):
            assert "every fatal" in question
            return rows

        source = SqlCandidateSource(parse_split(_SPLIT), run_sql, IndexedReportReader(index, "ns"))
        query = await source.candidates("q")
        assert [c.record_id for c in query.candidates] == ["E1", "E2", "E3"]
        assert [dict(c.fields) for c in query.candidates] == [{"state": "CA"}, {"state": "TX"}, {}]
        assert query.aggregation is AggregationKind.DISTINCT_LIST

    async def test_no_rows_or_no_report_link_gives_no_candidates(self):
        reader = IndexedReportReader(_Index({"E1.md": "r"}), "ns")

        async def no_rows(_q):
            return []

        async def unlinked(_q):
            return [{"state": "CA", "event_key": "Z9"}]

        split = parse_split(_SPLIT)
        none_found = SqlCandidateSource(split, no_rows, reader)
        assert await none_found.candidates("q") is None
        assert none_found.fallback_reason == "no_rows"
        not_linked = SqlCandidateSource(split, unlinked, reader)
        assert await not_linked.candidates("q") is None
        assert not_linked.fallback_reason == "no_report_link"

    async def test_a_failed_report_lookup_is_its_own_fallback_reason(self):
        class _Down(_Index):
            async def search_by_document_keys(self, *a, **kw):  # noqa: ARG002
                raise TimeoutError("opensearch")

        async def rows(_q):
            return [{"state": "CA", "event_key": "E1"}]

        source = SqlCandidateSource(parse_split(_SPLIT), rows, IndexedReportReader(_Down({}), "ns"))
        assert await source.candidates("q") is None
        assert source.fallback_reason == "report_lookup_error"

    async def test_a_list_with_no_answer_column_gives_no_candidates(self):
        async def rows(_q):
            return [{"event_key": "E1"}]

        source = SqlCandidateSource(parse_split(_SPLIT), rows, IndexedReportReader(_Index({"E1.md": "r"}), "ns"))
        assert await source.candidates("q") is None
        assert source.fallback_reason == "no_answer_column"

    async def test_every_candidate_is_returned_for_the_verify_step_to_cap(self):
        docs = {f"E{i}.md": "r" for i in range(5)}

        async def rows(_q):
            return [{"state": "CA", "event_key": f"E{i}"} for i in range(5)]

        source = SqlCandidateSource(parse_split(_SPLIT), rows, IndexedReportReader(_Index(docs), "ns"))
        query = await source.candidates("q")
        assert len(query.candidates) == 5


class TestCandidateCap:
    async def test_more_candidates_than_the_cap_is_a_lower_bound(self):
        from coa_serve.tier3.hybrid import HybridEngine, HybridQuery

        class _Source:
            async def candidates(self, query, *, deadline=None):  # noqa: ARG002
                return HybridQuery(
                    candidates=tuple(Candidate(record_id=f"E{i}") for i in range(5)),
                    aggregation=AggregationKind.COUNT,
                )

        class _Probe:
            async def check(self, candidate):
                from coa_serve.tier3.hybrid import ProbeResult

                return ProbeResult(record_id=candidate.record_id, matched=True)

        answer = await HybridEngine(_Source(), _Probe(), max_candidates=3).run("q")
        assert answer.total_candidates == 5
        assert answer.lower_bound is True


class _WholeReport:
    """The read tool over the fake index: returns each report whole, as production's ReadDocumentTool does."""

    def __init__(self, index: _Index) -> None:
        self._index = index

    async def invoke(self, *, namespace, source_key, max_chars):  # noqa: ARG002
        text = self._index.docs.get(source_key, "")
        return SimpleNamespace(chunks=[SimpleNamespace(text=text)] if text else [])


def _hybrid_env(*, split_reply: str = _SPLIT, rows: list[dict] | None = None, **build_kwargs):
    verdict = '{"tiers": ["structured", "knowledge"], "operation": "lookup"}'
    env = routing._build(
        verdict=verdict,
        composition=routing._composition(structured=True, unstructured=True),
        strategy_result=routing._strategy_result(
            rows=rows
            if rows is not None
            else [{"ev_id": "E1", "state": "CA"}, {"ev_id": "E2", "state": "TX"}, {"ev_id": "E3", "state": "AK"}],
            confidence=0.85,
        ),
        **build_kwargs,
    )
    probe_llm = _ProbeLLM(split_reply)
    index = _Index({"E1.md": "MATCH spatial disorientation", "E2.md": "engine failure", "E3.md": "MATCH again"})
    env.orch._hybrid_plan = HybridPlanDeps(
        splitter=BedrockHybridSplitter(probe_llm, guardrail_id="gr"),
        retriever=index,
        probe_llm=probe_llm,
        read_tool=_WholeReport(index),
        key_of=lambda c: c.source_doc_name,
        guardrail_id="gr",
    )
    env.probe_llm = probe_llm
    return env


class TestOrchestratorHybridPlan:
    async def test_a_hybrid_question_is_answered_from_every_candidate_report(self):
        env = _hybrid_env()
        trace = TraceCollector()
        resp = await env.orch.resolve(routing._request("which states had fatal helicopter accidents ...?"), trace=trace)
        assert "AK" in resp.result.synthesized_answer and "CA" in resp.result.synthesized_answer
        assert "TX" not in resp.result.synthesized_answer
        assert env.probe_llm.probes == 3
        env.agentic.resolve.assert_not_awaited()
        step = next(s for s in trace.steps if s.step == "hybrid.verify")
        assert step.detail == {"aggregation": "distinct_list", "candidates": 3, "matched": 2, "lowerBound": False}

    async def test_no_candidates_falls_back_to_deep_reasoning(self):
        env = _hybrid_env(rows=[])
        resp = await env.orch.resolve(routing._request("which states ...?"))
        assert resp.result.synthesized_answer == "deep answer"
        env.agentic.resolve.assert_awaited_once()

    async def test_an_unusable_split_falls_back_to_deep_reasoning(self):
        env = _hybrid_env(split_reply="not json")
        resp = await env.orch.resolve(routing._request("which states ...?"))
        assert resp.result.synthesized_answer == "deep answer"
        assert env.probe_llm.probes == 0

    async def test_without_the_seams_the_plan_runs_deep_reasoning(self):
        env = _hybrid_env()
        env.orch._hybrid_plan = None
        resp = await env.orch.resolve(routing._request("which states ...?"))
        assert resp.result.synthesized_answer == "deep answer"


class TestCandidateQueryStrategy:
    async def test_no_rows_from_the_writer_retries_once_with_the_sql_agent(self):
        env = _hybrid_env(rows=[])
        await env.orch.resolve(routing._request("which states ...?"))
        # The writer found nothing, so the agent ran once, then deep reasoning answered.
        assert env.deep_strategy.resolve.await_count == 1
        env.agentic.resolve.assert_awaited_once()

    async def test_rows_from_the_writer_skip_the_agent(self):
        env = _hybrid_env()
        await env.orch.resolve(routing._request("which states ...?"))
        env.deep_strategy.resolve.assert_not_awaited()

    async def test_a_pinned_strategy_runs_once_with_no_agent_retry(self):
        env = _hybrid_env(rows=[])
        await env.orch.resolve(routing._request("which states ...?", options={"strategy": "ontop"}))
        # The pinned strategy found nothing: no SQL-agent retry, deep reasoning answered.
        assert env.strategy.resolve.await_count == 1
        env.deep_strategy.resolve.assert_not_awaited()
        env.agentic.resolve.assert_awaited_once()


class TestHybridFailures:
    async def test_access_denied_on_the_candidate_query_propagates_and_skips_deep_reasoning(self):
        env = _hybrid_env()
        env.strategy.resolve.side_effect = AccessDeniedError("denied")
        with pytest.raises(AccessDeniedError):
            await env.orch.resolve(routing._request("which states ...?"))
        env.agentic.resolve.assert_not_awaited()
        assert env.probe_llm.probes == 0

    async def test_a_failed_candidate_query_falls_back_to_deep_reasoning_with_its_reason(self):
        env = _hybrid_env()
        env.strategy.resolve.side_effect = RuntimeError("athena down")
        env.deep_strategy.resolve.side_effect = RuntimeError("athena down")
        trace = TraceCollector()
        resp = await env.orch.resolve(routing._request("which states ...?"), trace=trace)
        assert resp.result.synthesized_answer == "deep answer"
        step = next(s for s in trace.steps if s.step == "hybrid.verify")
        assert step.detail == {"reason": "sql_no_result"}

    async def test_no_rows_is_recorded_as_the_fallback_reason(self):
        env = _hybrid_env(rows=[])
        trace = TraceCollector()
        await env.orch.resolve(routing._request("which states ...?"), trace=trace)
        step = next(s for s in trace.steps if s.step == "hybrid.verify")
        assert step.detail == {"reason": "no_rows"}

    async def test_a_slow_candidate_query_stops_in_time_for_the_fallback(self, monkeypatch):
        import time as _time

        from coa_serve import orchestrator as orch_mod
        from coa_serve.deadline import Deadline

        monkeypatch.setattr(orch_mod, "_HYBRID_MIN_CANDIDATE_S", 0.05)
        env = _hybrid_env(rows=[])
        env.orch._hybrid_fallback_reserve_s = 0.2

        async def slow_agent(*_a, **_k):
            await asyncio.sleep(30)  # an SQL agent that would outlast the request

        env.deep_strategy.resolve.side_effect = slow_agent
        trace = TraceCollector()
        start = _time.monotonic()
        resp = await env.orch.resolve(
            routing._request("which states ...?"), trace=trace, deadline=Deadline(budget_s=0.6)
        )
        assert _time.monotonic() - start < 2, "the candidate step leaves the reserve for the fallback"
        assert resp.result.synthesized_answer == "deep answer"
        step = next(s for s in trace.steps if s.step == "hybrid.verify")
        assert step.detail == {"reason": "sql_no_result"}

    async def test_too_little_time_left_goes_straight_to_deep_reasoning(self):
        from coa_serve.deadline import Deadline

        env = _hybrid_env()
        env.orch._hybrid_fallback_reserve_s = 35.0
        trace = TraceCollector()
        resp = await env.orch.resolve(
            routing._request("which states ...?"), trace=trace, deadline=Deadline(budget_s=38)
        )
        assert resp.result.synthesized_answer == "deep answer"
        assert env.probe_llm.probes == 0
        step = next(s for s in trace.steps if s.step == "hybrid.verify")
        assert step.detail == {"reason": "no_time"}

    async def test_a_hybrid_answer_blocked_by_the_output_guardrail_is_withheld(self):
        env = _hybrid_env(output_screener=routing._BlockingScreener())
        resp = await env.orch.resolve(routing._request("which states had fatal helicopter accidents ...?"))
        assert resp.result.guardrail_blocked is True
        assert "AK" not in (resp.result.synthesized_answer or "")
        assert "CA" not in (resp.result.synthesized_answer or "")
