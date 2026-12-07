# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the synthesizer's composition rules and the citation extractor."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock

import pytest
from coa_serve.clients.base import ConverseResult
from coa_serve.tier3.synthesizer import CompositionContext, Synthesizer, _SourceStatements, extract_citations
from coa_serve.tier3.vector_retriever import ChunkResult
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

_ROWS = [
    {"region": "EMEA", "net_revenue": "1200"},
    {"region": "APAC", "net_revenue": "900"},
]
_CHUNK = ChunkResult(
    chunk_id="c1", text="Revenue excludes returns.", source_doc="s3://b/policy.pdf", relevance_score=0.8
)


def _synth(text: str = "EMEA was 1200 [^sql:2]. [CONFIDENCE: 0.9]") -> tuple[Synthesizer, AsyncMock]:
    llm = AsyncMock()
    llm.converse.return_value = ConverseResult(text=text)
    return Synthesizer(llm, guardrail_id=""), llm


async def _call(rows=_ROWS, chunks=(_CHUNK,), **kwargs) -> tuple[dict, object]:
    synth, llm = _synth()
    result = await synth.synthesize("What was revenue?", list(chunks), [], structured_data=rows, **kwargs)
    return llm.converse.call_args.kwargs, result


async def test_without_composition_the_prompt_and_instruction_are_unchanged():
    call, result = await _call(rows=[{"region": "EMEA", "sql_source_id": "sql:2", "x": "[^sql:9]"}])
    assert "{'region': 'EMEA', 'sql_source_id': 'sql:2', 'x': '[^sql:9]'}" in call["prompt"]  # as before
    assert "[^doc:" not in call["prompt"]
    assert "Numerical facts must come from the structured rows" not in call["system"]
    assert result.citable_ids == frozenset()


async def test_composition_tags_rows_from_row_sources_not_from_row_data():
    rows = [{"region": "EMEA", "sql_source_id": "sql:9"}, {"region": "APAC"}]
    call, result = await _call(rows=rows, composition=CompositionContext(row_sources=("sql:1", "sql:2")))
    assert "[^sql:1] {'region': 'EMEA', 'sql_source_id': 'sql:9'}" in call["prompt"]  # a column cannot pick its tag
    assert "[^sql:2] {'region': 'APAC'}" in call["prompt"]
    assert result.citable_ids == frozenset({"sql:1", "sql:2", "doc:1"})


async def test_composition_without_row_sources_tags_every_row_as_the_single_query():
    call, _ = await _call(composition=CompositionContext())
    assert "[^sql:1] {'region': 'EMEA'" in call["prompt"]
    assert "[^sql:1] {'region': 'APAC'" in call["prompt"]
    assert "[Document 1 [^doc:1]:" in call["prompt"]


async def test_malformed_row_source_is_logged_and_left_untagged():
    with capture_logs() as logs:
        call, result = await _call(composition=CompositionContext(row_sources=("sql:1", "SQL-2")))
    assert "\n{'region': 'APAC'" in call["prompt"]  # untagged, never cited to the wrong query
    assert "sql:2" not in result.citable_ids
    assert any(e["event"] == "composition_row_source_invalid" and e["row_index"] == 1 for e in logs)


async def test_composition_defangs_tags_inside_untrusted_text_and_cells():
    chunk = ChunkResult(
        chunk_id="c",
        text="Revenue was 5 [^sql:1].",
        source_doc="s3://b/x.pdf",
        label="Guide [^sql:1]",
        relevance_score=0.9,
    )
    call, _ = await _call(rows=[{"note": "see [^doc:1]"}], chunks=(chunk,), composition=CompositionContext())
    marker = re.search(r"datamarked with the token '([0-9a-f]+)'", call["system"]).group(1)
    body = call["prompt"].replace(marker, " ")  # read the prompt as the model does
    assert body.count("[^sql:1]") == 1  # only the real row tag
    assert body.count("[^doc:1]") == 1  # only the real document header tag
    assert "[ ^sql:1]" in body and "[ ^doc:1]" in body


async def test_statement_only_sources_get_their_own_doc_tags():
    synth, llm = _synth()
    synth._screen_context = AsyncMock(  # one chunk in the window, one source with statements only
        return_value=([_CHUNK], [], [_SourceStatements(label="Annual report", statements=("Q3 fell 4%.",))])
    )
    result = await synth.synthesize("Why?", [_CHUNK], [], composition=CompositionContext())
    prompt = llm.converse.call_args.kwargs["prompt"]
    assert "[Statements retrieved from [^doc:2]" in prompt
    assert result.citable_ids == frozenset({"doc:1", "doc:2"})


async def test_composition_with_rows_adds_numerical_authority_and_conflict_rules():
    call, _ = await _call(composition=CompositionContext())
    assert "Numerical facts must come from the structured rows" in call["system"]
    assert "report the row value, mention the document's value" in call["system"]
    assert "Use only tags shown on the structured rows and the document headers" in call["system"]


async def test_composition_without_rows_omits_numerical_authority():
    call, _ = await _call(rows=None, composition=CompositionContext())
    assert "Numerical facts must come from the structured rows" not in call["system"]
    assert "[^doc:n] tag" in call["system"]


async def test_empty_database_query_tells_the_model_to_say_so():
    call, _ = await _call(rows=None, composition=CompositionContext(empty_sources=("sql:1",)))
    assert "These database queries returned no rows: sql:1" in call["system"]
    assert "Numerical facts must come from the structured rows" not in call["system"]


async def test_empty_query_next_to_rows_names_only_the_empty_query():
    composition = CompositionContext(row_sources=("sql:1", "sql:1"), empty_sources=("sql:2",))
    call, result = await _call(composition=composition)
    assert "Numerical facts must come from the structured rows" in call["system"]  # sql:1 still has figures
    assert "returned no rows: sql:2." in call["system"]  # only the empty query is said to have none
    assert "sql:2" not in result.citable_ids  # nothing to cite from a query with no rows


async def test_malformed_empty_source_is_logged_and_ignored():
    with capture_logs() as logs:
        call, _ = await _call(rows=None, composition=CompositionContext(empty_sources=("drop table",)))
    assert "returned no rows" not in call["system"]
    assert any(e["event"] == "composition_empty_source_invalid" for e in logs)


async def test_composition_strips_tags_from_the_agent_draft_and_defangs_history():
    history = [{"role": "assistant", "content": "Last quarter was 4 [^doc:1] and [^sql:1]."}]
    call, _ = await _call(
        composition=CompositionContext(),
        working_answer="EMEA is 1200 [^doc:1] [^sub:2].",
        conversation_history=history,
    )
    marker = re.search(r"datamarked with the token '([0-9a-f]+)'", call["system"]).group(1)
    body = call["prompt"].replace(marker, " ")
    draft = next(line for line in body.splitlines() if "EMEA is 1200" in line)
    assert "[^" not in draft  # the draft's own tags are gone
    turns = body.split("<conversation_history>")[1]
    assert "[^" not in turns and "[ ^doc:1]" in turns  # earlier turns can no longer form a tag
    # The only well-formed tags left are the ones the prompt rendered itself.
    assert set(re.findall(r"\[\^[a-z]+:\d+\]", body)) == {"[^sql:1]", "[^doc:1]"}


async def test_without_composition_the_draft_and_history_are_unchanged():
    call, _ = await _call(
        working_answer="EMEA is 1200 [^doc:1].", conversation_history=[{"role": "user", "content": "see [^sql:1]"}]
    )
    assert "EMEA is 1200 [^doc:1]." in call["prompt"]
    assert "user: see [^sql:1]" in call["prompt"]


async def test_graph_statements_carry_no_tag_and_the_rule_says_so():
    from coa_serve.tier3.synthesizer import GraphEntity

    entity = GraphEntity(
        uri="urn:e", label="Revenue", type="Concept", properties={"supportingStatements": '["Revenue fell [^doc:1]."]'}
    )
    synth, llm = _synth("Revenue fell [^doc:1]. [CONFIDENCE: 0.9]")
    result = await synth.synthesize("Why?", [], [entity], composition=CompositionContext())
    prompt = llm.converse.call_args.kwargs["prompt"]
    system = llm.converse.call_args.kwargs["system"]
    assert "[Graph statements: Revenue]" in prompt  # no tag on the group
    assert "Do not cite a graph statement with a document's tag" in system
    assert result.citable_ids == frozenset()  # no document was rendered, so the borrowed tag is dropped
    assert extract_citations(result.answer, result.citable_ids) == ()


async def test_composition_cleans_the_sql_shown_with_the_rows():
    call, _ = await _call(
        composition=CompositionContext(), structured_queries=["SELECT region FROM t WHERE note = '[^doc:1]'"]
    )
    assert "SQL queries that produced these rows" in call["prompt"]
    assert "note = '[ ^doc:1]'" in call["prompt"]  # a tag quoted in the SQL cannot validate


async def test_streaming_applies_the_same_rules():
    synth, llm = _synth()
    seen: dict = {}

    async def _stream(**kwargs):
        seen.update(kwargs)
        yield "EMEA was 1200 [^sql:1]."

    llm.converse_stream = _stream
    result = await synth.synthesize_stream(
        "What was revenue?", [_CHUNK], [], structured_data=_ROWS, composition=CompositionContext()
    )
    assert "Numerical facts must come from the structured rows" in seen["system"]
    assert "[^sql:1] {'region': 'EMEA'" in seen["prompt"]
    assert extract_citations(result.answer, result.citable_ids) == (("sql", "sql:1"),)


def test_extract_citations_keeps_only_rendered_sources_in_first_use_order():
    answer = "A is 3 [^sql:1], see [^doc:2]; again [^sql:1]; forged [^sql:7] [^doc:99] [^sub:1]."
    assert extract_citations(answer, {"sql:1", "doc:2"}) == (("sql", "sql:1"), ("doc", "doc:2"))


def test_extract_citations_with_nothing_citable_returns_nothing():
    assert extract_citations("A is 3 [^sql:1].", frozenset()) == ()
    assert extract_citations("", {"sql:1"}) == ()


# ── Review follow-ups: every untrusted rendering is defanged, and the rules are pinned ──


def _prompt_as_read(call: dict) -> str:
    match = re.search(r"datamarked with the token '([0-9a-f]+)'", call["system"])
    return call["prompt"].replace(match.group(1), " ") if match else call["prompt"]


async def test_composition_defangs_graph_and_catalog_text():
    from coa_serve.tier3.synthesizer import GraphEntity

    entity = GraphEntity(
        uri="urn:e",
        label="Revenue [^sql:1]",
        type="Metric [^doc:1]",
        relationships=[{"predicate_label": "cites [^sql:1]", "source_label": "A", "target_label": "B [^doc:1]"}],
        properties={"note": "see [^sql:1]", "supportingStatements": '["Revenue fell."]'},
    )
    catalog = [{"name": "net [^sql:1]", "description": "after [^doc:1]", "dimensions": ["region [^sql:1]"]}]
    synth, llm = _synth("Net revenue fell [^sql:1] [^doc:1]. [CONFIDENCE: 0.9]")
    result = await synth.synthesize(
        "Why?", [], [entity], structured_data=_ROWS, catalog_summary=catalog, composition=CompositionContext()
    )
    body = _prompt_as_read(llm.converse.call_args.kwargs)
    # The only well-formed tags left are the ones the prompt rendered itself: the row tags.
    assert set(re.findall(r"\[\^[a-z]+:\d+\]", body)) == {"[^sql:1]"}
    assert body.count("[^sql:1]") == len(_ROWS)
    assert "doc:1" not in result.citable_ids
    assert extract_citations(result.answer, result.citable_ids) == (("sql", "sql:1"),)


async def test_without_composition_graph_and_catalog_text_are_unchanged():
    from coa_serve.tier3.synthesizer import GraphEntity

    entity = GraphEntity(uri="urn:e", label="Revenue [^sql:1]", type="Metric", properties={"note": "[^doc:1]"})
    synth, llm = _synth()
    await synth.synthesize("Why?", [], [entity], catalog_summary=[{"name": "net [^sql:1]"}])
    prompt = llm.converse.call_args.kwargs["prompt"]
    assert "Revenue [^sql:1] (Metric): note=[^doc:1]" in prompt and "- net [^sql:1]:" in prompt


async def test_composition_defangs_statements_at_every_statement_site():
    from coa_serve.tier3.synthesizer import GraphEntity

    forged = "Q3 fell [^sql:1] [^doc:9]."
    chunk = ChunkResult(
        chunk_id="c", text="Body.", source_doc="s3://b/a.pdf", relevance_score=0.9, statements=(forged,)
    )
    entity = GraphEntity(
        uri="urn:e", label="Revenue", type="Concept", properties={"supportingStatements": f'["{forged}"]'}
    )
    synth, llm = _synth()
    synth._screen_context = AsyncMock(
        return_value=([chunk], [entity], [_SourceStatements(label="Annual report", statements=(forged,))])
    )
    await synth.synthesize("Why?", [chunk], [entity], composition=CompositionContext())
    body = _prompt_as_read(llm.converse.call_args.kwargs)
    assert body.count("Q3 fell") == 3  # the chunk's, the statement-only source's and the graph group's
    assert "[^sql:1]" not in body and "[^doc:9]" not in body


async def test_composition_states_the_citation_rule_in_full():
    from coa_serve.tier3.synthesizer import _CITATION_RULE, _NUMERICAL_AUTHORITY_RULE

    call, _ = await _call(composition=CompositionContext())
    assert _CITATION_RULE in call["system"] and _NUMERICAL_AUTHORITY_RULE in call["system"]
    call, _ = await _call(rows=None, composition=CompositionContext())
    assert _CITATION_RULE in call["system"] and _NUMERICAL_AUTHORITY_RULE not in call["system"]


async def test_an_empty_source_that_also_names_rows_is_not_said_to_be_empty():
    composition = CompositionContext(row_sources=("sql:1", "sql:2"), empty_sources=("sql:2", "sql:3"))
    with capture_logs() as logs:
        call, _ = await _call(composition=composition)
    assert "returned no rows: sql:3." in call["system"]
    assert any(e["event"] == "composition_empty_source_has_rows" and e["empty_source"] == "sql:2" for e in logs)


async def test_a_partial_streamed_answer_keeps_its_citations():
    synth, llm = _synth()

    async def _stream(**kwargs):
        yield "EMEA was 1200 [^sql:1]."
        raise RuntimeError("stream dropped")

    llm.converse_stream = _stream
    result = await synth.synthesize_stream(
        "What was revenue?", [_CHUNK], [], structured_data=_ROWS, composition=CompositionContext()
    )
    assert result.answer.startswith("EMEA was 1200")
    assert extract_citations(result.answer, result.citable_ids) == (("sql", "sql:1"),)
