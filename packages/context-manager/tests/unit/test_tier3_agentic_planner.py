# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ``BedrockStepPlanner`` with a mocked ``LLMClient`` returning scripted JSON."""

from __future__ import annotations

import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from coa_serve.tier3.agentic import planner as planner_module
from coa_serve.tier3.agentic.context import AccumulatedContext
from coa_serve.tier3.agentic.models import PlannerDecision, ReplySignals, StopSignalConfig, SubQuestion
from coa_serve.tier3.agentic.planner import BedrockStepPlanner


class FakeLLM:
    """Mock LLMClient.converse returning scripted text / behavior."""

    def __init__(self, *, text="{}", guardrail_blocked=False, raises=None):
        self._text = text
        self._guardrail_blocked = guardrail_blocked
        self._raises = raises
        self.calls: list[dict] = []

    async def converse(
        self, *, prompt, system=None, guardrail_id=None, guard_content=None, temperature=None, max_tokens=4096
    ):
        self.calls.append(
            {
                "prompt": prompt,
                "system": system,
                "guardrail_id": guardrail_id,
                "guard_content": guard_content,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
        )
        if self._raises is not None:
            raise self._raises
        return SimpleNamespace(text=self._text, guardrail_blocked=self._guardrail_blocked)


_SPECS = [
    {
        "name": "strategy:entity_based",
        "description": "Anchor an entity by name.",
        "input_schema": {"query": "str"},
        "output_schema": {"chunks": "list", "entities": "list"},
    },
    {
        "name": "ontology_lookup",
        "description": "Return the namespace ontology.",
        "input_schema": {},
        "output_schema": {"items": "list"},
    },
]


def _sq(text="Amazon competitors"):
    return SubQuestion(text=text)


@pytest.mark.unit
class TestProposeSteps:
    @pytest.mark.asyncio
    async def test_parses_candidates_into_decisions(self):
        text = (
            '{"candidates": [{"tool_name": "strategy:entity_based", '
            '"inputs": {"query": "Amazon"}, "reasoning": "anchor entity", '
            '"is_ad_hoc": false}]}'
        )
        planner = BedrockStepPlanner(FakeLLM(text=text))
        decisions = await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert len(decisions) == 1
        d = decisions[0]
        assert isinstance(d, PlannerDecision)
        assert d.tool_name == "strategy:entity_based"
        assert d.inputs == {"query": "Amazon"}
        assert d.reasoning == "anchor entity"
        assert d.is_ad_hoc is False

    @pytest.mark.asyncio
    async def test_parses_multiple_candidates(self):
        text = (
            '{"candidates": ['
            '{"tool_name": "ontology_lookup"},'
            '{"tool_name": "strategy:entity_based", "inputs": {"query": "Amazon"}}'
            "]}"
        )
        planner = BedrockStepPlanner(FakeLLM(text=text))
        decisions = await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert [d.tool_name for d in decisions] == ["ontology_lookup", "strategy:entity_based"]
        # Missing inputs default to {}; the controller checks the input contract later.
        assert decisions[0].inputs == {}

    @pytest.mark.asyncio
    async def test_tolerates_code_fences_and_prose(self):
        text = 'Here you go:\n```json\n{"candidates": [{"tool_name": "ontology_lookup"}]}\n```\nDone.'
        planner = BedrockStepPlanner(FakeLLM(text=text))
        decisions = await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert [d.tool_name for d in decisions] == ["ontology_lookup"]

    @pytest.mark.asyncio
    async def test_marks_ad_hoc(self):
        text = '{"candidates": [{"tool_name": "graph_traversal", "is_ad_hoc": true}]}'
        planner = BedrockStepPlanner(FakeLLM(text=text))
        decisions = await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert decisions[0].is_ad_hoc is True

    @pytest.mark.asyncio
    async def test_skips_entries_without_tool_name(self):
        text = '{"candidates": [{"inputs": {"query": "x"}}, {"tool_name": "ontology_lookup"}]}'
        planner = BedrockStepPlanner(FakeLLM(text=text))
        decisions = await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert [d.tool_name for d in decisions] == ["ontology_lookup"]

    @pytest.mark.asyncio
    async def test_chunk_window_advertised_only_when_registered(self):
        """The chunk-window guidance is appended to the system prompt ONLY when the
        chunk_window tool is present in tool_specs — otherwise the planner would
        select an unregistered tool (unknown_tool:chunk_window) and waste a step."""
        # Absent from _SPECS → not advertised.
        llm = FakeLLM(text='{"candidates": []}')
        planner = BedrockStepPlanner(llm)
        await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert "chunk-window tool" not in llm.calls[0]["system"]

        # Present in specs → advertised.
        specs_with_cw = [
            *_SPECS,
            {
                "name": "chunk_window",
                "description": "adjacent chunks",
                "input_schema": {},
                "output_schema": {},
            },
        ]
        llm2 = FakeLLM(text='{"candidates": []}')
        planner2 = BedrockStepPlanner(llm2)
        await planner2.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=specs_with_cw)
        assert "chunk-window tool" in llm2.calls[0]["system"]


@pytest.mark.unit
class TestProposeStepsDegradation:
    @pytest.mark.asyncio
    async def test_empty_when_no_tools(self):
        planner = BedrockStepPlanner(FakeLLM(text='{"candidates": [{"tool_name": "x"}]}'))
        decisions = await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=[])
        assert decisions == []

    @pytest.mark.asyncio
    async def test_empty_on_converse_error(self):
        planner = BedrockStepPlanner(FakeLLM(raises=RuntimeError("bedrock down")))
        decisions = await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert decisions is None  # a failed call is "no tool", never the planner's "enough"

    @pytest.mark.asyncio
    async def test_empty_on_guardrail_block(self):
        planner = BedrockStepPlanner(FakeLLM(text='{"candidates": []}', guardrail_blocked=True))
        decisions = await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert decisions is None  # a failed call is "no tool", never the planner's "enough"

    @pytest.mark.asyncio
    async def test_empty_on_unparseable(self):
        planner = BedrockStepPlanner(FakeLLM(text="not json at all"))
        decisions = await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert decisions is None  # a failed call is "no tool", never the planner's "enough"

    @pytest.mark.asyncio
    async def test_empty_when_candidates_not_list(self):
        planner = BedrockStepPlanner(FakeLLM(text='{"candidates": "nope"}'))
        decisions = await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert decisions is None  # a failed call is "no tool", never the planner's "enough"


@pytest.mark.unit
class TestCheckSufficiency:
    @pytest.mark.asyncio
    async def test_true(self):
        planner = BedrockStepPlanner(FakeLLM(text='{"sufficient": true}'))
        assert await planner.check_sufficiency(sub_question=_sq(), context=AccumulatedContext()) is True

    @pytest.mark.asyncio
    async def test_false(self):
        planner = BedrockStepPlanner(FakeLLM(text='{"sufficient": false}'))
        assert await planner.check_sufficiency(sub_question=_sq(), context=AccumulatedContext()) is False

    @pytest.mark.asyncio
    async def test_false_on_error(self):
        planner = BedrockStepPlanner(FakeLLM(raises=RuntimeError("down")))
        assert await planner.check_sufficiency(sub_question=_sq(), context=AccumulatedContext()) is False

    @pytest.mark.asyncio
    async def test_false_on_guardrail_block(self):
        planner = BedrockStepPlanner(FakeLLM(text='{"sufficient": true}', guardrail_blocked=True))
        assert await planner.check_sufficiency(sub_question=_sq(), context=AccumulatedContext()) is False

    @pytest.mark.asyncio
    async def test_false_on_unparseable(self):
        planner = BedrockStepPlanner(FakeLLM(text="maybe?"))
        assert await planner.check_sufficiency(sub_question=_sq(), context=AccumulatedContext()) is False

    @pytest.mark.asyncio
    async def test_false_when_missing_key(self):
        planner = BedrockStepPlanner(FakeLLM(text='{"other": true}'))
        assert await planner.check_sufficiency(sub_question=_sq(), context=AccumulatedContext()) is False


@pytest.mark.unit
class TestPlannerCallShape:
    @pytest.mark.asyncio
    async def test_guard_content_and_system_and_temperature(self):
        """Static guidance goes via ``system``; the sub-question is guard-tagged;
        the call is deterministic (temperature 0.0) and carries the guardrail id."""
        fake = FakeLLM(text='{"candidates": []}')
        planner = BedrockStepPlanner(fake, guardrail_id="gr-123")
        await planner.propose_steps(
            sub_question=_sq("Amazon competitors"), context=AccumulatedContext(), tool_specs=_SPECS
        )
        call = fake.calls[-1]
        assert call["system"] is not None and "planner" in call["system"].lower()
        assert call["guardrail_id"] == "gr-123"
        assert call["guard_content"] == "Question: Amazon competitors"
        assert call["temperature"] == 0.0

    @pytest.mark.asyncio
    async def test_context_summary_includes_ontology_edges(self):
        """When the ontology is resolved, its edge types appear in the prompt so
        the planner can choose meaningful traversals."""
        fake = FakeLLM(text='{"candidates": []}')
        planner = BedrockStepPlanner(fake)
        ctx = AccumulatedContext()
        ctx.ontology = SimpleNamespace(edge_types=("COMPETES_WITH", "HAS_FINANCIALS"))
        await planner.propose_steps(sub_question=_sq(), context=ctx, tool_specs=_SPECS)
        prompt = fake.calls[-1]["prompt"]
        assert "COMPETES_WITH" in prompt
        assert "HAS_FINANCIALS" in prompt

    @staticmethod
    def _summary(edge_types, present=()):
        ctx = SimpleNamespace(
            chunks=[], entities=[], rows=[], ontology=SimpleNamespace(edge_types=edge_types), present_edge_types=present
        )
        return BedrockStepPlanner._context_summary(ctx)

    def test_context_summary_keeps_non_ascii_edge_type_past_the_cap(self):
        """50 ASCII labels sort first; the non-ASCII one must still reach the planner (#1874)."""
        edge_types = tuple(sorted([f"relatesTo{i:02d}" for i in range(50)] + ["稼働する"]))
        summary = self._summary(edge_types)
        assert "稼働する" in summary
        assert "50 of 51 edge types shown" in summary

    def test_context_summary_takes_equal_numbers_of_each_script_in_list_order(self):
        ascii_labels = [f"rel{i:02d}" for i in range(40)]
        other_labels = [f"関係{i:02d}" for i in range(40)]
        summary = self._summary(tuple(sorted(ascii_labels + other_labels)))
        shown = summary.split("Edge types available for traversal: ")[1].split(" (50 of")[0].split(", ")
        assert [e for e in shown if e.isascii()] == ascii_labels[:25]
        assert [e for e in shown if not e.isascii()] == other_labels[:25]
        assert shown == sorted(shown)
        assert "50 of 80 edge types shown" in summary

    def test_context_summary_cuts_a_list_of_only_non_ascii_labels_at_the_cap(self):
        labels = tuple(f"関係{i:02d}" for i in range(60))
        summary = self._summary(labels)
        assert "関係49" in summary and "関係50" not in summary
        assert "50 of 60 edge types shown" in summary

    def test_context_summary_does_not_mention_a_cut_under_the_cap(self):
        summary = self._summary(("COMPETES_WITH", "稼働する"))
        assert "COMPETES_WITH, 稼働する" in summary
        assert "edge types shown" not in summary

    def test_context_summary_counts_cut_present_edge_types_in_order(self):
        present = tuple(f"p{i:02d}" for i in range(52))
        summary = self._summary(("A",), present)
        assert "p49" in summary and "p50" not in summary
        assert "50 of 52 edge types shown" in summary

    @pytest.mark.asyncio
    async def test_system_prompt_carries_graph_exploration_workflow(self):
        """The standing graph-exploration workflow (resolve ontology → anchor
        entities → follow relationships) is in the SYSTEM instruction, applies even
        to a bare question, and tells the planner the semantic search is automatic
        at the end so it focuses on graph exploration."""
        fake = FakeLLM(text='{"candidates": []}')
        planner = BedrockStepPlanner(fake)
        await planner.propose_steps(
            sub_question=_sq("What are NVIDIA's market segments?"),
            context=AccumulatedContext(),
            tool_specs=_SPECS,
        )
        system = fake.calls[-1]["system"].lower()
        assert "ontology" in system and "first" in system
        assert "anchor" in system and "entit" in system
        assert "relationship" in system or "travers" in system
        assert "even when" in system or "standing strategy" in system
        assert "semantic search" in system and ("end of the session" in system or "automatically" in system)

    @pytest.mark.asyncio
    async def test_assess_system_carries_language_constraint(self):
        """The assess prompt (which produces working_answer, later injected
        into synthesis as <agent_preliminary_findings>) must instruct the model to write in
        the sub-question's language, so it cannot seed a foreign language into synthesis."""
        fake = FakeLLM(text='{"sufficient": true, "working_answer": "ok"}')
        planner = BedrockStepPlanner(fake)
        await planner.assess(sub_question=_sq("How is permission enforced?"), context=AccumulatedContext())
        system = fake.calls[-1]["system"]
        assert "LANGUAGE:" in system
        assert "SAME language as the sub-question" in system
        # Explicitly tells it to ignore the (possibly foreign-language) gathered context.
        assert "ignore their language" in system.lower()


@pytest.mark.unit
class TestStructuredRowsVisibility:
    """Rows gathered by structured tools must be visible to BOTH planner prompts."""

    @pytest.mark.asyncio
    async def test_propose_prompt_reports_rows(self):
        fake = FakeLLM(text='{"candidates": []}')
        planner = BedrockStepPlanner(fake)
        ctx = AccumulatedContext()
        ctx.rows.extend([{"base_dt": "2026-06-01", "au": 63044}, {"base_dt": "2026-06-02", "au": 61890}])
        await planner.propose_steps(sub_question=_sq(), context=ctx, tool_specs=_SPECS)
        prompt = fake.calls[-1]["prompt"]
        assert "2 structured data row(s)" in prompt
        assert "2026-06-01" in prompt

    @pytest.mark.asyncio
    async def test_assess_prompt_carries_row_content(self):
        fake = FakeLLM(text='{"sufficient": true, "answer": "ok"}')
        planner = BedrockStepPlanner(fake)
        ctx = AccumulatedContext()
        ctx.rows.append({"country": "US", "revenue": 34317184})
        await planner.assess(sub_question=_sq(), context=ctx)
        prompt = fake.calls[-1]["prompt"]
        assert "Structured data rows gathered" in prompt
        assert "34317184" in prompt

    @pytest.mark.asyncio
    async def test_assess_without_rows_unchanged(self):
        fake = FakeLLM(text='{"sufficient": false, "answer": ""}')
        planner = BedrockStepPlanner(fake)
        await planner.assess(sub_question=_sq(), context=AccumulatedContext())
        assert "Structured data rows gathered" not in fake.calls[-1]["prompt"]


@pytest.mark.unit
class TestLazyImportInvariant:
    def test_importing_planner_does_not_import_graphrag(self):
        """``import ...agentic.planner`` must NOT import ``graphrag_toolkit``."""
        code = (
            "import sys; "
            "import coa_serve.tier3.agentic.planner; "
            "leaked = sorted(m for m in sys.modules if m == 'graphrag_toolkit' "
            "or m.startswith('graphrag_toolkit.')); "
            "assert not leaked, leaked; "
            "print('OK')"
        )
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
        assert result.returncode == 0, (
            f"importing planner leaked graphrag_toolkit or failed.\nstdout={result.stdout}\nstderr={result.stderr}"
        )
        assert "OK" in result.stdout


class _SeqLLM:
    """A ``converse`` fake that returns ``replies`` in order and records each call."""

    def __init__(self, *replies):
        self._replies = list(replies)
        self.calls: list[dict] = []

    async def converse(self, *, prompt, system=None, **_):
        self.calls.append({"prompt": prompt, "system": system})
        return SimpleNamespace(text=self._replies.pop(0), guardrail_blocked=False)


def _single_call_ctx(**fields):
    ctx = AccumulatedContext()
    ctx.single_call_steps = True
    for name, value in fields.items():
        setattr(ctx, name, value)
    return ctx


_ON = StopSignalConfig(telemetry=True)


@pytest.mark.unit
class TestStopSignalPrompts:
    @pytest.fixture(autouse=True)
    def _no_env(self, monkeypatch):
        # The knobs come only from the injected StopSignalConfig; clear both env
        # names so no test depends on (or leaks) the process environment.
        monkeypatch.delenv("DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE", raising=False)
        monkeypatch.delenv("AGENTIC_SUFFICIENCY_MIN_CONFIDENCE", raising=False)

    async def test_env_var_does_not_change_the_prompt(self, monkeypatch):
        monkeypatch.setenv("DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE", "0.9")
        fake = FakeLLM(text='{"sufficient": true, "working_answer": "x"}')
        await BedrockStepPlanner(fake).assess(sub_question=_sq(), context=AccumulatedContext())
        assert '"confidence"' not in fake.calls[-1]["system"]

    async def test_default_propose_and_assess_prompts_do_not_ask_for_signals(self):
        fake = FakeLLM(text='{"candidates": []}')
        planner = BedrockStepPlanner(fake, stop_signals=StopSignalConfig())
        await planner.propose_steps(sub_question=_sq(), context=_single_call_ctx(), tool_specs=_SPECS)
        await planner.assess(sub_question=_sq(), context=AccumulatedContext())
        assert all('"confidence"' not in c["system"] for c in fake.calls)
        assert "REPORT YOUR CONFIDENCE" not in fake.calls[0]["system"]

    @pytest.mark.parametrize(
        "config",
        [
            StopSignalConfig(telemetry=True),
            StopSignalConfig(min_confidence=0.7),
            StopSignalConfig(similarity_threshold=0.9),
        ],
    )
    async def test_any_knob_elicits_on_single_call_propose(self, config):
        fake = FakeLLM(text='{"candidates": []}')
        planner = BedrockStepPlanner(fake, stop_signals=config)
        await planner.propose_steps(sub_question=_sq(), context=_single_call_ctx(), tool_specs=_SPECS)
        system = fake.calls[0]["system"]
        assert system.endswith(planner_module._STOP_SIGNALS_INSTRUCTION)
        assert "at most 600 characters" in system

    async def test_assess_loop_propose_is_not_elicited(self):
        fake = FakeLLM(text='{"candidates": []}')
        planner = BedrockStepPlanner(fake, stop_signals=_ON)
        await planner.propose_steps(sub_question=_sq(), context=AccumulatedContext(), tool_specs=_SPECS)
        assert "REPORT YOUR CONFIDENCE" not in fake.calls[0]["system"]

    async def test_elicited_assess_only_swaps_the_response_shape(self):
        plain, elicited = FakeLLM(text="{}"), FakeLLM(text="{}")
        ctx = AccumulatedContext()
        ctx.answer_language = "en"
        await BedrockStepPlanner(plain).assess(sub_question=_sq(), context=ctx)
        await BedrockStepPlanner(elicited, stop_signals=_ON).assess(sub_question=_sq(), context=ctx)
        base, new = plain.calls[0]["system"], elicited.calls[0]["system"]
        prefix = base.removesuffix(planner_module._ASSESS_RESPONSE_SHAPE)
        assert new == prefix + planner_module._ASSESS_RESPONSE_SHAPE_WITH_CONFIDENCE
        assert plain.calls[0]["prompt"] == elicited.calls[0]["prompt"]

    async def test_repair_turn_asks_for_the_same_fields(self):
        repair = '{"candidates": [], "confidence": 0.8, "working_answer": "A"}'
        fake = _SeqLLM('{"candidates": [', repair)
        planner = BedrockStepPlanner(fake, stop_signals=_ON)
        ctx = _single_call_ctx(planner_parse_retry=True)
        assert await planner.propose_steps(sub_question=_sq(), context=ctx, tool_specs=_SPECS) == []
        assert fake.calls[1]["prompt"].endswith(planner_module._PARSE_REPAIR_SUFFIX_WITH_SIGNALS)
        assert '"confidence"' in planner_module._PARSE_REPAIR_SUFFIX_WITH_SIGNALS
        assert ctx.last_stop_signals == ReplySignals(
            confidence=0.8, working_answer="A", repaired=True, reply_chars=len(repair)
        )

    async def test_default_repair_turn_is_mains(self):
        fake = _SeqLLM('{"candidates": [', '{"candidates": []}')
        planner = BedrockStepPlanner(fake)
        ctx = _single_call_ctx(planner_parse_retry=True)
        await planner.propose_steps(sub_question=_sq(), context=ctx, tool_specs=_SPECS)
        assert fake.calls[1]["prompt"].endswith(planner_module._PARSE_REPAIR_SUFFIX)
        assert ctx.last_stop_signals is None


@pytest.mark.unit
class TestConfidenceParsing:
    @pytest.mark.parametrize("value", [0, 0.0, 0.42, 1, 1.0])
    def test_accepts_plain_numbers_in_range(self, value):
        assert planner_module.parse_confidence(value) == float(value)

    @pytest.mark.parametrize(
        "value",
        [True, False, "0.8", "high", "nan", 85, 70.0, 1.5, -1, -0.01, float("nan"), float("inf"), None, [0.5], 10**400],
    )
    def test_rejects_bool_string_percent_and_out_of_range(self, value):
        assert planner_module.parse_confidence(value) is None


@pytest.mark.unit
class TestStopSignalCarrier:
    async def test_propose_writes_parsed_signals(self):
        reply = (
            '{"candidates": [{"tool_name": "ontology_lookup"}], "confidence": 0.35, '
            '"working_answer": "  ' + "x" * 700 + '  "}'
        )
        ctx = _single_call_ctx()
        planner = BedrockStepPlanner(FakeLLM(text=reply), stop_signals=_ON)
        decisions = await planner.propose_steps(sub_question=_sq(), context=ctx, tool_specs=_SPECS)
        assert [d.tool_name for d in decisions] == ["ontology_lookup"]
        signals = ctx.last_stop_signals
        assert signals.confidence == 0.35
        assert signals.working_answer == "x" * 600
        assert signals.repaired is False
        assert signals.reply_chars == len(reply)

    @pytest.mark.parametrize("raw", ["true", '"0.9"', "85", "1.5", "-1"])
    async def test_malformed_confidence_is_no_signal(self, raw):
        ctx = _single_call_ctx()
        reply = '{"candidates": [], "confidence": ' + raw + ', "working_answer": "A"}'
        await BedrockStepPlanner(FakeLLM(text=reply), stop_signals=_ON).propose_steps(
            sub_question=_sq(), context=ctx, tool_specs=_SPECS
        )
        assert ctx.last_stop_signals.confidence is None
        assert ctx.last_stop_signals.working_answer == "A"

    async def test_failed_propose_writes_nothing(self):
        ctx = _single_call_ctx()
        planner = BedrockStepPlanner(FakeLLM(raises=RuntimeError("boom")), stop_signals=_ON)
        assert await planner.propose_steps(sub_question=_sq(), context=ctx, tool_specs=_SPECS) is None
        assert ctx.last_stop_signals is None

    async def test_no_tools_writes_nothing(self):
        ctx = _single_call_ctx()
        fake = FakeLLM(text='{"candidates": [], "confidence": 1.0}')
        assert (
            await BedrockStepPlanner(fake, stop_signals=_ON).propose_steps(
                sub_question=_sq(), context=ctx, tool_specs=[]
            )
            == []
        )
        assert fake.calls == []
        assert ctx.last_stop_signals is None

    async def test_assess_writes_confidence_and_keeps_the_working_answer(self):
        ctx = AccumulatedContext()
        reply = '{"sufficient": true, "confidence": 0.9, "working_answer": " the answer "}'
        planner = BedrockStepPlanner(FakeLLM(text=reply), stop_signals=_ON)
        assert await planner.assess(sub_question=_sq(), context=ctx) == (True, "the answer")
        assert ctx.last_stop_signals == ReplySignals(
            confidence=0.9, working_answer="the answer", reply_chars=len(reply)
        )

    async def test_assess_error_writes_nothing(self):
        ctx = AccumulatedContext()
        planner = BedrockStepPlanner(FakeLLM(raises=RuntimeError("boom")), stop_signals=_ON)
        assert await planner.assess(sub_question=_sq(), context=ctx) == (False, "")
        assert ctx.last_stop_signals is None

    async def test_default_assess_writes_nothing(self):
        ctx = AccumulatedContext()
        planner = BedrockStepPlanner(FakeLLM(text='{"sufficient": true, "confidence": 0.9}'))
        await planner.assess(sub_question=_sq(), context=ctx)
        assert ctx.last_stop_signals is None
