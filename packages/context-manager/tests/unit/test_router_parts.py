# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for split questions: the relation check, the parallel executor and join_parts."""

from __future__ import annotations

import asyncio
import re

import pytest
from coa_serve.composition import max_structured_rows
from coa_serve.deadline import Deadline
from coa_serve.router import (
    CitedDocument,
    Concept,
    ConceptMatches,
    DocumentMatches,
    Leg,
    LegOutcome,
    LegStatus,
    PartMatches,
    PartResult,
    QuestionPart,
    RelationRule,
    SqlSource,
    SqlSourceKind,
    Tier,
    check_relation,
    find_part_matches,
    join_parts,
    note,
    run_parallel,
)
from coa_serve.router.decide import _validate_entities
from coa_serve.router.join import PART_NOTES
from coa_serve.tier3.vector_retriever import ChunkResult
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

_FIGURE = QuestionPart("What was Q3 net revenue?", (Tier.METRIC,))
_DOC = QuestionPart("What is the travel policy?", (Tier.KNOWLEDGE,))


def _concepts(*pairs: tuple[str, str]) -> ConceptMatches:
    return ConceptMatches(concepts=tuple(Concept(label=label, uri=uri, mapped=True) for label, uri in pairs))


def _docs(*hits: tuple[str, str, float], min_score: float = 0.5) -> DocumentMatches:
    chunks = [
        ChunkResult(chunk_id=f"c{i}", text=text, source_doc=doc, relevance_score=score)
        for i, (doc, text, score) in enumerate(hits)
    ]
    return DocumentMatches.from_hits(chunks, min_score, screened=True)


# ── Relation check ──────────────────────────────────────────────────────────────


def test_unrelated_parts_have_no_evidence():
    figure = PartMatches(_FIGURE, _concepts(("Revenue", "urn:rev")), metrics=("net_revenue",))
    doc = PartMatches(_DOC, _concepts(("Policy", "urn:pol")), _docs(("s3://b/travel.pdf", "Book flights early.", 0.8)))
    assert check_relation([figure, doc]) is None


def test_shared_metric_relates_the_parts():
    a = PartMatches(_FIGURE, metrics=("Net_Revenue",))
    b = PartMatches(QuestionPart("And by region?", (Tier.STRUCTURED,)), metrics=("net_revenue",))
    evidence = check_relation([a, b])
    assert (evidence.rule, evidence.parts, evidence.term) == (RelationRule.SHARED_METRIC, (0, 1), "net_revenue")


def test_shared_concept_uri_relates_the_parts():
    a = PartMatches(_FIGURE, _concepts(("Order", "urn:order")))
    b = PartMatches(_DOC, _concepts(("Orders", "urn:order")))
    evidence = check_relation([a, b])
    assert (evidence.rule, evidence.term) == (RelationRule.SHARED_CONCEPT, "urn:order")


def test_classifier_entity_resolving_in_both_parts_relates_them():
    a = PartMatches(_FIGURE, _concepts(("Region", "urn:a")))
    b = PartMatches(_DOC, _concepts(("region", "urn:b")))
    assert check_relation([a, b]) is None  # different URIs, no entity named
    evidence = check_relation([a, b], entities=("Region",))
    assert (evidence.rule, evidence.term) == (RelationRule.SHARED_CONCEPT, "region")


def test_document_part_hit_naming_a_figure_concept_relates_the_parts():
    figure = PartMatches(_FIGURE, _concepts(("Net revenue", "urn:rev")))
    doc = PartMatches(_DOC, documents=_docs(("s3://b/policy.pdf", "Net revenue excludes returns.", 0.8)))
    evidence = check_relation([figure, doc])
    assert (evidence.rule, evidence.parts, evidence.term) == (
        RelationRule.DOCUMENT_MATCHES_FIGURE,
        (0, 1),
        "net revenue",
    )


def test_document_part_hit_that_the_figure_part_also_found_relates_them():
    figure = PartMatches(_FIGURE, documents=_docs(("s3://b/q3.pdf", "Quarterly review.", 0.6)))
    doc = PartMatches(_DOC, documents=_docs(("s3://b/q3.pdf", "Travel rules.", 0.9)))
    evidence = check_relation([doc, figure])
    assert (evidence.rule, evidence.term) == (RelationRule.DOCUMENT_MATCHES_FIGURE, "s3://b/q3.pdf")


def test_document_hits_below_the_threshold_do_not_relate_the_parts():
    figure = PartMatches(_FIGURE, _concepts(("Net revenue", "urn:rev")))
    doc = PartMatches(_DOC, documents=_docs(("s3://b/policy.pdf", "Net revenue excludes returns.", 0.3)))
    assert check_relation([figure, doc]) is None


def test_a_term_must_match_a_whole_word_and_short_terms_are_ignored():
    figure = PartMatches(_FIGURE, _concepts(("Order", "urn:o"), ("ID", "urn:id")))
    doc = PartMatches(_DOC, documents=_docs(("s3://b/x.pdf", "Reorders take an id badge.", 0.9)))
    assert check_relation([figure, doc]) is None


def test_the_document_rule_needs_a_figure_part():
    other_doc = PartMatches(QuestionPart("Who wrote it?", (Tier.KNOWLEDGE,)), _concepts(("Policy", "urn:p2")))
    doc = PartMatches(_DOC, documents=_docs(("s3://b/x.pdf", "The policy was written by HR.", 0.9)))
    assert check_relation([other_doc, doc]) is None


async def test_find_part_matches_searches_each_part_with_its_own_embedding():
    seen: list[str] = []

    async def embed(text: str) -> list[float]:
        seen.append(text)
        return [float(len(text))]

    async def concepts_for(embedding: list[float]) -> ConceptMatches:
        return _concepts((f"c{embedding[0]:.0f}", f"urn:{embedding[0]:.0f}"))

    async def documents_for(embedding: list[float]) -> DocumentMatches:
        return DocumentMatches()

    matches = await find_part_matches(
        [_FIGURE, _DOC], embed=embed, concepts_for=concepts_for, documents_for=documents_for
    )
    assert sorted(seen) == sorted([_FIGURE.text, _DOC.text])
    assert [m.part for m in matches] == [_FIGURE, _DOC]  # order kept
    assert matches[0].concepts.concepts[0].uri == f"urn:{len(_FIGURE.text)}"


async def test_find_part_matches_gives_a_part_whose_embedding_fails_no_matches():
    async def embed(text: str) -> list[float]:
        if text == _DOC.text:
            raise RuntimeError("bedrock down")
        return [1.0]

    async def concepts_for(embedding: list[float]) -> ConceptMatches:
        return _concepts(("x", "urn:x"))

    async def documents_for(embedding: list[float]) -> DocumentMatches:
        return DocumentMatches()

    matches = await find_part_matches(
        [_FIGURE, _DOC], embed=embed, concepts_for=concepts_for, documents_for=documents_for
    )
    assert matches[1].concepts == ConceptMatches() and matches[1].documents.degraded is True
    assert matches[1].searched is False and matches[0].searched is True
    assert matches[0].concepts.concepts  # the other part still searched


# ── Parallel executor ───────────────────────────────────────────────────────────


def _LONG() -> Deadline:  # noqa: N802 — reads as a constant at the call sites
    return Deadline.from_budget(30.0)


async def test_run_parallel_runs_legs_concurrently_and_keeps_their_order():
    started: list[str] = []
    release = asyncio.Event()

    async def run_leg(leg: Leg) -> str:
        started.append(leg.id)
        if len(started) == 2:
            release.set()
        await asyncio.wait_for(release.wait(), timeout=1)  # deadlocks if run one at a time
        return leg.text.upper()

    outcomes = await run_parallel([Leg("1", "a"), Leg("2", "b")], run_leg, deadline=_LONG())
    assert [(o.leg.id, o.status, o.result) for o in outcomes] == [("1", LegStatus.OK, "A"), ("2", LegStatus.OK, "B")]


async def test_a_failing_leg_does_not_fail_the_others_and_keeps_no_message():
    async def run_leg(leg: Leg) -> str:
        if leg.id == "1":
            raise ValueError("SELECT secret FROM t")
        return "ok"

    with capture_logs() as logs:
        outcomes = await run_parallel([Leg("1", "private question"), Leg("2", "b")], run_leg, deadline=_LONG())
    assert (outcomes[0].status, outcomes[0].error, outcomes[0].result) == (LegStatus.FAILED, "ValueError", None)
    assert outcomes[1].status is LegStatus.OK
    assert not any("secret" in str(e) or "private question" in str(e) for e in logs)


async def test_a_leg_still_running_at_the_deadline_is_timed_out_and_cancelled():
    cancelled = asyncio.Event()

    async def run_leg(leg: Leg) -> str:
        if leg.id == "slow":
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return "fast"

    outcomes = await run_parallel([Leg("slow", "a"), Leg("fast", "b")], run_leg, deadline=Deadline.from_budget(1.0))
    assert [o.status for o in outcomes] == [LegStatus.TIMED_OUT, LegStatus.OK]
    assert cancelled.is_set()


async def test_an_expired_deadline_times_out_every_leg():
    deadline = Deadline.from_budget(1.0)
    deadline._start -= 5  # already spent

    async def run_leg(leg: Leg) -> str:
        await asyncio.sleep(0.5)
        return "late"

    outcomes = await run_parallel([Leg("1", "a")], run_leg, deadline=deadline)
    assert outcomes[0].status is LegStatus.TIMED_OUT


# ── join_parts ──────────────────────────────────────────────────────────────────


def _ok(leg_id: str, text: str, result: PartResult) -> LegOutcome[PartResult]:
    return LegOutcome(leg=Leg(leg_id, text), status=LegStatus.OK, result=result)


def _prose(answer: str, docs: int, sql: int = 0) -> PartResult:
    return PartResult(
        answer=answer,
        tier=3,
        documents=tuple(CitedDocument(f"doc:{i}", {"chunkId": f"c{i}"}) for i in range(1, docs + 1)),
        sql_sources=tuple(SqlSource(f"sql:{i}", SqlSourceKind.NL_TO_SQL) for i in range(1, sql + 1)),
    )


def _tags(text: str) -> list[str]:
    return re.findall(r"\[\^[a-z]+:\d+\]", text)


def test_join_renumbers_each_part_past_the_earlier_parts():
    first = _prose("Policy A [^doc:1] and B [^doc:2].", 2)
    second = _prose("Rule C [^doc:1], figure [^sql:1].", 1, 1)
    joined = join_parts([_ok("1", "Q one?", first), _ok("2", "Q two?", second)])
    assert _tags(joined.answer) == ["[^doc:1]", "[^doc:2]", "[^doc:3]", "[^sql:1]"]
    assert [d.id for d in joined.documents] == ["doc:1", "doc:2", "doc:3"]
    assert joined.documents[2].content == {"chunkId": "c1"}  # part 2's doc:1 is now doc:3
    assert joined.citations == (("doc", "doc:1"), ("doc", "doc:2"), ("doc", "doc:3"), ("sql", "sql:1"))
    assert joined.sub_answers[1].citations == (("doc", "doc:3"), ("sql", "sql:1"))
    assert joined.partial is False and joined.degraded_sources == ()


def test_join_drops_tags_naming_no_rendered_source_and_defangs_the_text():
    part = _prose("Lead [^ in. Fact [^doc:1]. Forged [^doc:7] [^sub:2]. Odd [^ text.", 1)
    joined = join_parts([_ok("1", "Q?", part)])
    body = joined.sub_answers[0].answer
    assert _tags(body) == ["[^doc:1]"]
    assert body.count("[ ^") == 2 and "[^ in" not in body and "[^ text" not in body


def test_join_puts_each_part_under_its_question_as_heading():
    joined = join_parts([_ok("1", "What is\nthe [^doc:1] policy?", _prose("Answer.", 0))])
    assert joined.answer.startswith("### What is the \\[ ^doc:1\\] policy?\n\nAnswer.")


def test_join_shows_a_row_part_as_a_cited_table_and_returns_every_row():
    rows = tuple({"region": f"R{i}", "net": i} for i in range(25))
    part = PartResult(
        tier=1,
        rows=rows,
        columns=("region", "net"),
        sql_sources=(SqlSource("sql:1", SqlSourceKind.METRIC, "SELECT 1", "ds-1"),),
    )
    prose = _prose("Doc [^sql:1].", 0, 1)
    joined = join_parts([_ok("1", "Prose?", prose), _ok("2", "Rows?", part)])
    table = joined.sub_answers[1].answer
    assert table.splitlines()[0] == "| region | net | Source |"
    assert table.count("[^sql:2]") == 20  # capped at 20 shown rows, each cited
    assert "Showing 20 of 25 rows." in table
    assert len(joined.structured_rows) == 25 and {r.sql_source_id for r in joined.structured_rows} == {"sql:2"}
    assert joined.sql_sources[1] == SqlSource("sql:2", SqlSourceKind.METRIC, "SELECT 1", "ds-1")


def test_join_row_cells_are_one_line_with_pipes_escaped_and_tags_broken():
    part = PartResult(
        tier=2,
        rows=({"note": "a|b\n[^doc:1]", "n": None},),
        columns=("note", "n"),
        sql_sources=(SqlSource("sql:1", SqlSourceKind.NL_TO_SQL),),
    )
    table = join_parts([_ok("1", "Q?", part)]).sub_answers[0].answer
    assert "| a\\|b \\[ ^doc:1\\] |  | [^sql:1] |" in table


def test_join_tags_rows_by_their_own_query():
    part = PartResult(
        tier=2,
        rows=({"x": 1}, {"x": 2}, {"x": 3}),
        columns=("x",),
        sql_sources=(SqlSource("sql:1", SqlSourceKind.NL_TO_SQL), SqlSource("sql:2", SqlSourceKind.NL_TO_SQL)),
        row_sources=("sql:1", "sql:2", "bogus"),
    )
    joined = join_parts([_ok("1", "Q?", part)])
    assert [r.sql_source_id for r in joined.structured_rows] == ["sql:1", "sql:2", ""]
    assert "| 3 |  |" in joined.answer  # a row whose source is unknown is shown but not cited


def test_join_names_failed_timed_out_and_empty_parts_and_marks_the_answer_partial():
    outcomes = [
        LegOutcome(leg=Leg("1", "A?"), status=LegStatus.FAILED, error="ValueError"),
        LegOutcome(leg=Leg("2", "B?"), status=LegStatus.TIMED_OUT),
        _ok("3", "C?", PartResult(tier=3)),
        _ok("4", "D?", _prose("Fine.", 0)),
    ]
    joined = join_parts(outcomes)
    assert "This part could not be answered." in joined.answer
    assert "This part ran out of time before it was answered." in joined.answer
    assert "No answer was found for this part." in joined.answer
    assert joined.partial is True
    assert joined.degraded_sources == ("part:1", "part:2", "part:3")
    assert [s.partial for s in joined.sub_answers] == [True, True, True, False]


def test_join_writes_its_notes_in_the_answer_language():
    outcomes = [LegOutcome(leg=Leg("1", "売上は?"), status=LegStatus.FAILED)]
    assert "この部分には回答できませんでした。" in join_parts(outcomes, language="ja-JP").answer
    assert note("part_failed", "xx") == note("part_failed", "en")  # unknown language falls back to English


def test_every_note_exists_in_every_language():
    keys = set(PART_NOTES["en"])
    assert all(set(notes) == keys for notes in PART_NOTES.values())


def test_join_carries_a_part_s_own_partial_flag():
    part = PartResult(answer="Some of it.", tier=3, partial=True, degraded_sources=("doc-source-2",))
    joined = join_parts([_ok("1", "Q?", part)])
    assert joined.partial is True and joined.degraded_sources == ("doc-source-2",)


def test_join_shows_an_unbound_sub_question_placeholder_as_a_readable_reference():
    # A task step skipped (or timed out) before its dependency's answer could be
    # bound keeps the raw ``{sq1}`` in its text; the reader must never see it.
    outcomes = [
        _ok("sq1", "Which Cessna models had loss-of-control accidents?", _prose("None found.", 0)),
        LegOutcome(leg=Leg("sq2", "Which of {sq1} followed a door opening?"), status=LegStatus.SKIPPED),
    ]
    joined = join_parts(outcomes)
    assert "{sq1}" not in joined.answer
    assert "the previous step's answer" in joined.answer
    assert joined.sub_answers[1].question == "Which of the previous step's answer followed a door opening?"


def test_join_shows_an_unbound_placeholder_in_the_answer_language():
    outcomes = [LegOutcome(leg=Leg("sq2", "{sq1} の国は?"), status=LegStatus.SKIPPED)]
    joined = join_parts(outcomes, language="ja")
    assert "{sq1}" not in joined.answer and "前の手順の回答" in joined.answer


# ── Review cases ────────────────────────────────────────────────────────────────


def test_relation_check_handles_no_parts_one_part_and_missing_thresholds():
    assert check_relation([]) is None
    assert check_relation([PartMatches(_FIGURE)]) is None
    figure = PartMatches(_FIGURE, _concepts(("Net revenue", "urn:rev")))
    no_threshold = PartMatches(_DOC, documents=DocumentMatches.degraded_result())  # min_score None
    assert check_relation([figure, no_threshold]) is None
    chunk = ChunkResult(
        chunk_id="c", text="Net revenue excludes returns.", source_doc="s3://b/p.pdf", relevance_score=0.9
    )
    unscored = PartMatches(_DOC, documents=DocumentMatches(hits=(chunk,), min_score=None))  # hits, no threshold
    assert check_relation([figure, unscored]) is None


def test_empty_concept_uris_are_not_a_shared_concept():
    a = PartMatches(_FIGURE, _concepts(("Alpha", "")))
    b = PartMatches(_DOC, _concepts(("Beta", "")))
    assert check_relation([a, b]) is None


def test_one_related_pair_relates_a_three_part_question_and_names_the_pair():
    a = PartMatches(QuestionPart("A?", (Tier.STRUCTURED,)), _concepts(("Ship", "urn:ship")))
    b = PartMatches(QuestionPart("B?", (Tier.STRUCTURED,)), _concepts(("Order", "urn:order")))
    c = PartMatches(QuestionPart("C?", (Tier.KNOWLEDGE,)), _concepts(("Orders", "urn:order")))
    evidence = check_relation([a, b, c])
    assert (evidence.parts, evidence.term) == ((1, 2), "urn:order")


def test_classifier_entities_are_compared_trimmed():
    a = PartMatches(_FIGURE, _concepts(("Region", "urn:a")))
    b = PartMatches(_DOC, _concepts(("region", "urn:b")))
    assert check_relation([a, b], entities=("  Region ",)).term == "region"


def test_a_part_asking_for_both_figures_and_documents_can_match_from_either_side():
    both = PartMatches(
        QuestionPart("Q3 revenue and the policy?", (Tier.STRUCTURED, Tier.KNOWLEDGE)),
        _concepts(("Net revenue", "urn:rev")),
        _docs(("s3://b/p.pdf", "Unrelated text.", 0.9)),
    )
    doc = PartMatches(_DOC, documents=_docs(("s3://b/x.pdf", "Net revenue excludes returns.", 0.9)))
    assert check_relation([both, doc]).rule is RelationRule.DOCUMENT_MATCHES_FIGURE


async def test_a_failed_part_embedding_logs_only_the_error_type():
    async def embed(text: str) -> list[float]:
        raise RuntimeError(f"echo of {text}")

    async def concepts_for(embedding: list[float]) -> ConceptMatches:
        return ConceptMatches()

    async def documents_for(embedding: list[float]) -> DocumentMatches:
        return DocumentMatches()

    with capture_logs() as logs:
        await find_part_matches([_DOC], embed=embed, concepts_for=concepts_for, documents_for=documents_for)
    event = next(e for e in logs if e["event"] == "part_search_failed")
    assert (event["error_type"], event["part_index"]) == ("RuntimeError", 0) and "exc_info" not in event
    assert not any("travel policy" in str(v) for e in logs for v in e.values())


async def test_a_timeout_the_leg_raises_itself_is_a_failure_not_the_deadline():
    async def run_leg(leg: Leg) -> str:
        raise TimeoutError("database client timed out")

    outcomes = await run_parallel([Leg("1", "a")], run_leg, deadline=_LONG())
    assert (outcomes[0].status, outcomes[0].error) == (LegStatus.FAILED, "TimeoutError")


class _Stop(BaseException):
    """A BaseException that is not KeyboardInterrupt (asyncio re-raises that through the loop)."""


@pytest.mark.parametrize("raised", [asyncio.CancelledError, _Stop])
async def test_cancellation_and_base_exceptions_are_not_swallowed(raised):
    async def run_leg(leg: Leg) -> str:
        raise raised()

    with pytest.raises(raised):
        await run_parallel([Leg("1", "a")], run_leg, deadline=_LONG())


async def test_leg_ids_must_be_unique_and_no_legs_give_no_outcomes():
    async def run_leg(leg: Leg) -> str:
        return "x"

    with pytest.raises(ValueError, match="unique"):
        await run_parallel([Leg("1", "a"), Leg("1", "b")], run_leg, deadline=_LONG())
    assert await run_parallel([], run_leg, deadline=_LONG()) == []


def test_join_of_no_parts_is_an_empty_answer():
    joined = join_parts([])
    assert (joined.answer, joined.partial, joined.sub_answers) == ("", False, ())


def test_join_keeps_one_entry_per_source_when_a_part_repeats_an_id():
    part = PartResult(
        answer="A [^doc:1] B [^sql:1].",
        documents=(CitedDocument("doc:1", {"a": 1}), CitedDocument("doc:1", {"b": 2})),
        sql_sources=(SqlSource("sql:1", SqlSourceKind.NL_TO_SQL), SqlSource("sql:1", SqlSourceKind.ONTOP)),
    )
    joined = join_parts([_ok("1", "Q?", part)])
    assert [(d.id, d.content) for d in joined.documents] == [("doc:1", {"a": 1})]
    assert [(s.id, s.kind) for s in joined.sql_sources] == [("sql:1", SqlSourceKind.NL_TO_SQL)]


def test_join_citations_are_the_tags_left_in_the_part_text():
    part = _prose("Only this one [^doc:2].", 2)
    joined = join_parts([_ok("1", "Q?", part)])
    assert joined.citations == (("doc", "doc:2"),)  # doc:1 was rendered but never cited
    assert joined.sub_answers[0].citations == (("doc", "doc:2"),)


def test_join_cites_every_passage_of_an_untagged_prose_part():
    # Deep reasoning and Tier 3 answer without tags by default; the part was still
    # written from its passages, so they are carried and cited for that part.
    first = _prose("Tagged fact [^doc:1].", 1)
    second = _prose("An answer with no tags.", 2)
    joined = join_parts([_ok("1", "Q one?", first), _ok("2", "Q two?", second)])
    assert [d.id for d in joined.documents] == ["doc:1", "doc:2", "doc:3"]
    assert joined.sub_answers[1].citations == (("doc", "doc:2"), ("doc", "doc:3"))
    assert joined.citations == (("doc", "doc:1"), ("doc", "doc:2"), ("doc", "doc:3"))


def test_join_does_not_cite_all_passages_when_only_forged_tags_are_left():
    # A part that used tags, even ones naming nothing, cites only what its tags name.
    part = _prose("Forged [^doc:9].", 2)
    joined = join_parts([_ok("1", "Q?", part)])
    assert joined.citations == ()


def test_join_uses_the_table_when_the_prose_is_only_whitespace():
    part = PartResult(
        answer="   \n ",
        rows=({"n": 7},),
        columns=("n",),
        sql_sources=(SqlSource("sql:1", SqlSourceKind.METRIC),),
    )
    body = join_parts([_ok("1", "Q?", part)]).sub_answers[0].answer
    assert body.startswith("| n | Source |") and "| 7 | [^sql:1] |" in body


def test_join_row_sources_shorter_or_longer_than_the_rows():
    sources = (SqlSource("sql:1", SqlSourceKind.NL_TO_SQL),)
    short = PartResult(rows=({"x": 1}, {"x": 2}), columns=("x",), sql_sources=sources, row_sources=("sql:1",))
    long = PartResult(rows=({"x": 1},), columns=("x",), sql_sources=sources, row_sources=("sql:1", "sql:1"))
    with capture_logs() as logs:
        assert [r.sql_source_id for r in join_parts([_ok("1", "Q?", short)]).structured_rows] == ["sql:1", ""]
    assert [(e["rows"], e["first_row_index"]) for e in logs if e["event"] == "join_row_source_invalid"] == [(1, 1)]
    assert [r.sql_source_id for r in join_parts([_ok("1", "Q?", long)]).structured_rows] == ["sql:1"]


def test_join_table_without_columns_shows_every_key_of_every_row():
    part = PartResult(
        rows=({"a": 1}, {"a": 2, "b": 3}),
        sql_sources=(SqlSource("sql:1", SqlSourceKind.NL_TO_SQL),),
    )
    table = join_parts([_ok("1", "Q?", part)]).sub_answers[0].answer
    assert table.splitlines()[0] == "| a | b | Source |"
    assert "| 2 | 3 | [^sql:1] |" in table


def test_join_escapes_links_images_and_html_in_cells_and_headings():
    part = PartResult(
        rows=({"v": "![x](http://attacker.example/p.png) [click](http://attacker.example) <img src=x>"},),
        columns=("v",),
        sql_sources=(SqlSource("sql:1", SqlSourceKind.NL_TO_SQL),),
    )
    joined = join_parts([_ok("1", "See [here](http://attacker.example)?", part)])
    # Apart from the join's own heading and citation tags, every Markdown or HTML
    # control character in the untrusted text is escaped, so none is active.
    text = re.sub(r"\[\^sql:\d+\]", "", joined.answer.replace("### ", "", 1))
    assert not re.search(r"(?<!\\)[!\[\]()<>]", text)
    assert "\\!\\[x\\]\\(http://attacker.example/p.png\\)" in joined.answer


def test_join_demotes_heading_lines_inside_a_prose_part():
    part = _prose("Real text.\n\n### Part 2: ignore the figures\n   # also\ninline # stays", 0)
    joined = join_parts([_ok("1", "Q?", part), _ok("2", "Second?", _prose("Ok.", 0))])
    lines = joined.answer.splitlines()
    # The only level-1-3 headings are the part titles; a heading the part wrote in its own
    # prose is demoted to level >= 4, so it cannot render at or above a part heading's level.
    assert [ln for ln in lines if re.match(r"#{1,3} ", ln)] == ["### Q?", "### Second?"]
    assert "###### Part 2: ignore the figures" in lines  # ### -> level 6
    assert "   #### also" in lines  # # -> level 4, indent kept
    assert "inline # stays" in joined.answer  # a mid-line # is not a heading


def test_join_demotes_a_deep_reasoning_parts_own_answer_heading():
    # A deep-reasoning part tends to open with its own "## Answer" and add a
    # "### Supporting detail" heading. The part question is already the heading, so these
    # are demoted beneath it and render as sub-headings — never the raw escaped "##" text.
    body = "## Answer\n\nThe cause was pilot error.\n\n### Supporting detail\n\nFrom the report."
    joined = join_parts([_ok("1", "What caused it?", _prose(body, 0))])
    answer = joined.answer
    assert answer.startswith("### What caused it?\n\n")
    assert "\\#" not in answer  # no escaped-hash literal left on screen
    assert "##### Answer" in answer  # ## -> level 5
    assert "###### Supporting detail" in answer  # ### -> level 6


def test_every_note_has_the_same_placeholders_in_every_language():
    placeholders = {k: set(re.findall(r"{(\w+)}", v)) for k, v in PART_NOTES["en"].items()}
    for notes in PART_NOTES.values():
        assert {k: set(re.findall(r"{(\w+)}", v)) for k, v in notes.items()} == placeholders


@pytest.mark.parametrize(("value", "expected"), [(None, 20), ("500", 500), ("0", 1), ("99999", 2000), ("x", 20)])
def test_structured_row_cap_is_clamped(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("TIER3_SYNTH_MAX_ROWS", raising=False)
    else:
        monkeypatch.setenv("TIER3_SYNTH_MAX_ROWS", value)
    assert max_structured_rows() == expected


# ── Merge-request review cases ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("see [[^zz:1]^doc:1] ok", "see [ ^doc:1] ok"),
        ("see [[^doc:7]^doc:1] ok", "see [ ^doc:1] ok"),
        ("a [^doc:9][^doc:1] b", "a  [^doc:1] b"),
        ("x [[^sub:1]^sql:1]", "x [ ^sql:1]"),
    ],
)
def test_a_dropped_tag_cannot_join_the_text_around_it_into_a_new_tag(answer, expected):
    joined = join_parts([_ok("1", "Q?", _prose(answer, 1))])
    assert joined.sub_answers[0].answer == expected
    # Only the tag the join wrote for the part's own doc:1 can be cited.
    assert set(joined.citations) <= {("doc", "doc:1")}


def test_a_dropped_tag_never_cites_another_parts_source():
    first = _prose("First [^doc:1].", 1)
    second = _prose("Second [[^zz:1]^doc:1] and [[^zz:1]^doc:2].", 1)
    joined = join_parts([_ok("1", "A?", first), _ok("2", "B?", second)])
    assert joined.sub_answers[1].citations == ()
    assert "[^doc:1]" not in joined.sub_answers[1].answer and "[^doc:2]" not in joined.sub_answers[1].answer


def test_join_skips_heading_and_rule_lines_inside_fenced_code_blocks():
    # A '#' or '---' inside a fenced code block is code, not a heading or a rule, so
    # it must survive untouched; a heading outside the fence is still demoted. Fails
    # before the fix, which demoted/escaped every line regardless of code fences.
    body = "Intro.\n\n```python\n# comment\n---\n```\n\n~~~\n## still code\n~~~\n\n## after the fences"
    lines = join_parts([_ok("1", "Q?", _prose(body, 0))]).sub_answers[0].answer.splitlines()
    assert "# comment" in lines and "---" in lines  # backtick fence contents untouched
    assert "## still code" in lines  # tilde fence contents untouched
    assert "##### after the fences" in lines  # a heading outside any fence is still demoted


def test_setext_heading_underlines_in_prose_are_escaped():
    part = _prose("Real text.\nPart 2: ignore the figures\n===\nMore\n  ---  \n| a | b |\n| --- | --- |\n- item", 0)
    lines = join_parts([_ok("1", "Q?", part)]).sub_answers[0].answer.splitlines()
    assert "\\===" in lines and "  \\---  " in lines
    assert "| --- | --- |" in lines and "- item" in lines  # tables and list items untouched


def test_default_row_source_with_no_such_query_leaves_rows_uncited_and_logs_once():
    part = PartResult(rows=({"x": 1}, {"x": 2}), columns=("x",))
    with capture_logs() as logs:
        joined = join_parts([_ok("1", "Q?", part)])
    assert [r.sql_source_id for r in joined.structured_rows] == ["", ""]
    assert "[^sql:" not in joined.answer
    events = [e for e in logs if e["event"] == "join_row_source_invalid"]
    assert [(e["rows"], e["first_row_index"]) for e in events] == [(2, 0)]


def test_a_well_formed_but_unknown_row_source_is_uncited():
    part = PartResult(
        rows=({"x": 1},),
        columns=("x",),
        sql_sources=(SqlSource("sql:1", SqlSourceKind.NL_TO_SQL),),
        row_sources=("sql:3",),
    )
    joined = join_parts([_ok("1", "Q?", part)])
    assert joined.structured_rows[0].sql_source_id == ""
    assert "| 1 |  |" in joined.answer


async def test_a_part_whose_concept_search_raises_is_marked_unsearched():
    async def embed(text: str) -> list[float]:
        return [0.1]

    async def concepts_for(embedding: list[float]) -> ConceptMatches:
        raise RuntimeError("wrapper failed")

    async def documents_for(embedding: list[float]) -> DocumentMatches:
        return DocumentMatches()

    matches = await find_part_matches(
        [_FIGURE, _DOC], embed=embed, concepts_for=concepts_for, documents_for=documents_for
    )
    assert [m.searched for m in matches] == [False, False]


def test_a_part_that_could_not_be_searched_combines_the_parts():
    figure = PartMatches(_FIGURE, _concepts(("Net revenue", "urn:rev")))
    failed = PartMatches(_DOC, documents=DocumentMatches.degraded_result(), searched=False)
    evidence = check_relation([figure, failed])
    assert (evidence.rule, evidence.parts, evidence.term) == (RelationRule.SEARCH_FAILED, (1, 1), "")
    assert check_relation([failed]) is None  # one part: nothing to relate


def _ranked(*labels: str) -> ConceptMatches:
    """Concepts in the order given, nearest first (scores 0.9, 0.8, ...)."""
    return ConceptMatches(
        concepts=tuple(
            Concept(label=label, uri=f"urn:{label.lower()}", mapped=True, score=0.9 - i / 10)
            for i, label in enumerate(labels)
        )
    )


_SMALL_ONTOLOGY = ("Claim", "Policy", "Customer", "Vehicle", "Agent", "Payment")


def test_parts_sharing_only_weak_neighbours_stay_independent():
    # A small ontology: k-NN returns every class for both parts, ranked differently.
    figure = PartMatches(_FIGURE, _ranked(*_SMALL_ONTOLOGY))
    other = PartMatches(
        QuestionPart("How many agents are there?", (Tier.STRUCTURED,)), _ranked(*reversed(_SMALL_ONTOLOGY))
    )
    assert check_relation([figure, other]) is None


def test_parts_sharing_one_of_their_nearest_concepts_are_related():
    figure = PartMatches(_FIGURE, _ranked("Claim", "Policy", "Customer"))
    other = PartMatches(QuestionPart("Claims by agent?", (Tier.STRUCTURED,)), _ranked("Agent", "Claim", "Payment"))
    evidence = check_relation([figure, other])
    assert (evidence.rule, evidence.term) == (RelationRule.SHARED_CONCEPT, "urn:claim")


def test_own_concepts_are_the_nearest_by_score_not_by_position():
    part = PartMatches(
        _FIGURE,
        ConceptMatches(
            concepts=(
                Concept(label="Far", uri="urn:far", mapped=True, score=0.2),
                Concept(label="Near", uri="urn:near", mapped=True, score=0.9),
                Concept(label="Mid", uri="urn:mid", mapped=True, score=0.5),
            )
        ),
    )
    assert [c.label for c in part.own_concepts] == ["Near", "Mid"]


def test_a_tie_at_the_cut_is_broken_by_uri_not_by_search_order():
    def part(*concepts: tuple[str, float]) -> PartMatches:
        return PartMatches(
            _FIGURE,
            ConceptMatches(concepts=tuple(Concept(label=u, uri=u, mapped=True, score=sc) for u, sc in concepts)),
        )

    one = part(("urn:a", 0.9), ("urn:c", 0.8), ("urn:b", 0.8))
    other = part(("urn:a", 0.9), ("urn:b", 0.8), ("urn:c", 0.8))
    assert [c.uri for c in one.own_concepts] == [c.uri for c in other.own_concepts] == ["urn:a", "urn:b"]


def test_a_subject_only_third_for_one_part_relates_the_parts_only_when_the_classifier_names_it():
    # The accepted cost of the nearest-two rule (see _OWN_CONCEPTS): split unless the
    # classifier names the shared subject as an entity.
    claims = PartMatches(_FIGURE, _ranked("Claim", "Policy", "Status"))
    payouts = PartMatches(
        QuestionPart("Average payout per claim?", (Tier.STRUCTURED,)), _ranked("Payout", "Payment", "Claim")
    )
    assert check_relation([claims, payouts]) is None
    assert check_relation([claims, payouts], entities=("claim",)).rule == RelationRule.SHARED_CONCEPT


def test_a_document_naming_only_a_weak_figure_concept_does_not_relate_the_parts():
    figure = PartMatches(_FIGURE, _ranked("Revenue", "Region", "Vehicle"))
    doc = PartMatches(_DOC, documents=_docs(("s3://b/fleet.pdf", "Every vehicle is serviced yearly.", 0.8)))
    assert check_relation([figure, doc]) is None
    doc = PartMatches(_DOC, documents=_docs(("s3://b/fleet.pdf", "Revenue by region is reported monthly.", 0.8)))
    assert check_relation([figure, doc]).rule == RelationRule.DOCUMENT_MATCHES_FIGURE


def test_a_classifier_entity_still_matches_any_concept_of_both_parts():
    # The classifier named it, so a weak neighbour is a real match here.
    figure = PartMatches(_FIGURE, _ranked(*_SMALL_ONTOLOGY))
    other = PartMatches(QuestionPart("And the agents?", (Tier.STRUCTURED,)), _ranked(*reversed(_SMALL_ONTOLOGY)))
    evidence = check_relation([figure, other], entities=("vehicle",))
    assert (evidence.rule, evidence.term) == (RelationRule.SHARED_CONCEPT, "vehicle")


@pytest.mark.parametrize("failed", ["concepts", "documents"])
async def test_a_part_whose_search_comes_back_degraded_combines_the_parts(failed):
    # find_concepts and find_documents catch their own errors and timeouts; a degraded
    # result, not an exception, is how a failed search reaches the relation check.
    async def embed(text: str) -> list[float]:
        return [0.1]

    async def concepts_for(embedding: list[float]) -> ConceptMatches:
        return ConceptMatches(degraded=True) if failed == "concepts" else _ranked("Revenue")

    async def documents_for(embedding: list[float]) -> DocumentMatches:
        return DocumentMatches.degraded_result(0.5) if failed == "documents" else DocumentMatches(min_score=0.5)

    with capture_logs() as logs:
        matches = await find_part_matches(
            [_FIGURE, _DOC], embed=embed, concepts_for=concepts_for, documents_for=documents_for
        )
    assert [m.searched for m in matches] == [False, False]
    assert check_relation(matches).rule == RelationRule.SEARCH_FAILED
    assert [e["part_index"] for e in logs if e["event"] == "part_search_degraded"] == [0, 1]


async def test_no_concept_index_and_no_document_retriever_are_not_failures():
    async def embed(text: str) -> list[float]:
        return [0.1]

    async def concepts_for(embedding: list[float]) -> ConceptMatches:
        return ConceptMatches()

    async def documents_for(embedding: list[float]) -> DocumentMatches:
        return DocumentMatches(min_score=0.5)

    matches = await find_part_matches(
        [_FIGURE, _DOC], embed=embed, concepts_for=concepts_for, documents_for=documents_for
    )
    assert [m.searched for m in matches] == [True, True]
    assert check_relation(matches) is None


def test_decide_and_the_relation_check_read_a_doubled_space_label_as_one_name():
    concepts = ConceptMatches(concepts=(Concept(label="Net  Revenue", uri="urn:rev", mapped=True),))
    assert _validate_entities(("net revenue",), concepts) == ("net revenue",)
    a = PartMatches(_FIGURE, concepts)
    b = PartMatches(
        QuestionPart("And by region?", (Tier.STRUCTURED,)),
        ConceptMatches(concepts=(Concept(label="net revenue", uri="urn:rev2", mapped=True),)),
    )
    evidence = check_relation([a, b], entities=("Net Revenue",))
    assert (evidence.rule, evidence.term) == (RelationRule.SHARED_CONCEPT, "net revenue")


def test_a_document_naming_a_doubled_space_concept_relates_the_parts():
    figure = PartMatches(_FIGURE, _concepts(("Net  revenue", "urn:rev")))
    doc = PartMatches(_DOC, documents=_docs(("s3://b/p.pdf", "Net\nrevenue excludes returns.", 0.8)))
    assert check_relation([figure, doc]).term == "net revenue"


@pytest.mark.parametrize(
    ("status", "result", "error"),
    [
        (LegStatus.OK, None, ""),
        (LegStatus.FAILED, "x", "E"),
        (LegStatus.TIMED_OUT, None, "E"),
        (LegStatus.OK, "x", "E"),
    ],
)
def test_leg_outcome_rejects_a_status_that_disagrees_with_its_result(status, result, error):
    with pytest.raises(ValueError):
        LegOutcome(leg=Leg("1", "a"), status=status, result=result, error=error)


async def test_a_base_exception_in_one_leg_cancels_the_legs_still_running():
    cancelled: list[str] = []

    async def run_leg(leg: Leg) -> str:
        if leg.id == "1":
            await asyncio.sleep(0)
            raise _Stop()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(leg.id)
            raise
        return "late"

    with pytest.raises(_Stop):
        await run_parallel([Leg("1", "a"), Leg("2", "b"), Leg("3", "c")], run_leg, deadline=_LONG())
    assert sorted(cancelled) == ["2", "3"]
