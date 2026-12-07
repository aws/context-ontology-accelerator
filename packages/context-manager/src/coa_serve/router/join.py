# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Join a compound question's part answers into one answer, with no LLM call.

Each part goes under its own heading, the part's question as the classifier
split it (already in the user's language):

- a prose part (Tier 3 or deep reasoning) keeps its answer; its citation ids are
  renumbered past the earlier parts' ids and the tags in its text rewritten to
  match, because every part numbers its own sources from 1. The part's citations
  are the tags left in its text, so the text and the citation list always agree;
  an answer with no tag at all (synthesis without composition) cites every
  passage it was written from;
- a row part (Tier 1 or Tier 2, rows and no prose) is shown as a table of its
  first rows, each row cited ``[^sql:n]`` when its query is known; every row also
  goes into ``structured_rows`` (all of them, not only the rows shown);
- a failed, timed-out, skipped or empty part gets a short note from :data:`PART_NOTES`, in
  the answer language, and makes the answer ``partial``.

Part text and row cells are untrusted. ``[^`` in them is broken up and a tag
that names no source of the part is dropped, so only tags the join writes can be
cited. Row cells are written with Markdown link, image and HTML syntax escaped,
so a database value cannot make the reader's browser fetch a URL or show a link.
A heading a part writes in its own prose (a deep-reasoning part tends to open with
``## Answer`` and add ``### Supporting detail``) is demoted beneath the part's own
``###`` heading, so it renders as a clean sub-heading rather than the raw ``##``
text an earlier escape left on screen, and can never pose as another part's
heading. The joined answer still goes through the serve output guardrail when it
is wired in.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import structlog

from ..composition import (
    ANY_CITATION_TAG_RE,
    CITATION_TAG_RE,
    MAX_CELL_LENGTH,
    defang,
    max_structured_rows,
    valid_sql_source_id,
)
from .executor import LegOutcome, LegStatus

logger = structlog.get_logger(__name__)

# Markdown that can fetch or link (images, links, autolinks, HTML) or set code spans.
_MARKDOWN_ACTIVE = re.compile(r"([\\`*_\[\]()!<>#|~])")
# A heading a part writes in its own prose, up to three spaces of indent as CommonMark
# allows. The ATX marker (``#``..``######``, which must be followed by a space or the
# line end) is matched without consuming the heading text, so only the marker is
# rewritten; a setext underline (``===`` / ``---``) that turns the line above into a
# heading is matched whole so it can be neutralised.
_ATX_HEADING_PREFIX = re.compile(r"(?m)^( {0,3})(#{1,6})(?=[ \t]|$)")
_SETEXT_UNDERLINE = re.compile(r"(?m)^( {0,3})(=+[ \t]*|-+[ \t]*)$")
# A fenced code block (CommonMark §4.5): it opens with three or more backticks or
# tildes, up to three spaces of indent, and an optional info string (a backtick
# fence's info string may not contain a backtick). It closes with a line of only
# the same fence character, at least as long as the opener, trailing spaces
# allowed. Heading and thematic-break lines inside such a block are code, not
# Markdown, so they are left untouched.
_CODE_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CODE_FENCE_CLOSE_RE = re.compile(r"^ {0,3}([`~]{3,})[ \t]*$")
# A part's own prose heading is demoted to at least this level, one below the part's
# ``###`` title, so it reads as a sub-heading of the part and can never render at or
# above a part heading's level.
_MIN_BODY_HEADING_LEVEL = 4

# A task sub-question's unbound dependency placeholder (``{sq1}``). A step that was
# skipped or timed out before the earlier answer it names could be bound in keeps
# the raw ``{sqN}`` in its text (``run_task`` never bound it). That token is internal
# wiring, meaningless to a reader, so the displayed question replaces it with a
# readable reference rather than showing ``{sq1}`` verbatim. Compound parts carry no
# such placeholder, so this is a no-op for them.
_UNBOUND_PLACEHOLDER = re.compile(r"\{sq[1-9][0-9]?\}")

# The note for a part with no result, by how it ended.
_MISSING_NOTE = {LegStatus.TIMED_OUT: "part_timed_out", LegStatus.SKIPPED: "part_skipped"}

# Longest heading shown for a part.
_MAX_HEADING_CHARS = 200

# Fixed text the join writes, keyed so the wiring step renders it in the answer
# language. Add a language by adding its block; unknown languages fall back to English.
PART_NOTES: Mapping[str, Mapping[str, str]] = {
    "en": {
        "part_failed": "This part could not be answered.",
        "part_timed_out": "This part ran out of time before it was answered.",
        "part_empty": "No answer was found for this part.",
        "part_skipped": "This part was not run because a part it needs gave no answer it could use.",
        "rows_truncated": "Showing {shown} of {total} rows.",
        "source_column": "Source",
        "pending_reference": "the previous step's answer",
    },
    "ja": {
        "part_failed": "この部分には回答できませんでした。",
        "part_timed_out": "この部分は時間内に回答できませんでした。",
        "part_empty": "この部分の回答は見つかりませんでした。",
        "part_skipped": "必要な部分から使える回答が得られなかったため、この部分は実行しませんでした。",
        "rows_truncated": "{total} 行のうち {shown} 行を表示しています。",
        "source_column": "出典",
        "pending_reference": "前の手順の回答",
    },
}


def note(key: str, language: str | None = None, **values: object) -> str:
    """The note ``key`` in ``language`` (a BCP 47 tag; its primary subtag is used), else English."""
    primary = (language or "en").split("-")[0].lower()
    return PART_NOTES.get(primary, PART_NOTES["en"]).get(key, PART_NOTES["en"][key]).format(**values)


class SqlSourceKind(StrEnum):
    """How a source query was produced (the API's ``SqlSourceKind``)."""

    METRIC = "metric"
    NL_TO_SQL = "nl_to_sql"
    ONTOP = "ontop"


@dataclass(frozen=True)
class SqlSource:
    """A query behind some rows: its id (``sql:n``), how it was produced, and its text."""

    id: str
    kind: SqlSourceKind
    query: str = ""
    data_source_id: str = ""


@dataclass(frozen=True)
class CitedDocument:
    """A document passage an answer can cite: its id (``doc:n``) and the passage as returned."""

    id: str
    content: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PartResult:
    """What one part's plan returned, as the join needs it (mapped by the wiring step).

    The tags in ``answer`` (``[^doc:n]``, ``[^sql:n]``) name entries of
    ``documents`` and ``sql_sources``. ``row_sources`` names each row's query,
    parallel to ``rows``; empty means every row came from ``sql:1``, and a missing
    or malformed entry leaves that row uncited (logged).
    """

    answer: str = ""
    tier: int | None = None
    execution_mode: str | None = None
    documents: tuple[CitedDocument, ...] = ()
    sql_sources: tuple[SqlSource, ...] = ()
    rows: tuple[Mapping[str, Any], ...] = ()
    columns: tuple[str, ...] = ()
    row_sources: tuple[str, ...] = ()
    partial: bool = False
    degraded_sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class StructuredRow:
    """A row the answer's figures come from, tagged with its query."""

    values: Mapping[str, Any]
    sql_source_id: str


@dataclass(frozen=True)
class SubAnswer:
    """One part's answer, as returned in ``sub_answers``."""

    id: str
    question: str
    answer: str
    tier: int | None = None
    execution_mode: str | None = None
    citations: tuple[tuple[str, str], ...] = ()
    partial: bool = False


@dataclass(frozen=True)
class JoinedAnswer:
    """The compound answer: one text, and every source renumbered into one id space."""

    answer: str
    citations: tuple[tuple[str, str], ...] = ()
    documents: tuple[CitedDocument, ...] = ()
    sql_sources: tuple[SqlSource, ...] = ()
    structured_rows: tuple[StructuredRow, ...] = ()
    sub_answers: tuple[SubAnswer, ...] = ()
    partial: bool = False
    degraded_sources: tuple[str, ...] = ()


@dataclass
class _Ids:
    """The renumbering so far: how many documents and queries the earlier parts used."""

    docs: int = 0
    sql: int = 0

    def remap(self, result: PartResult) -> tuple[dict[str, str], list[CitedDocument], list[SqlSource]]:
        """New ids for this part's sources, past the earlier parts' ids, and the sources renumbered.

        A source id the part repeats keeps its first entry, so each id names one source.
        """
        mapping: dict[str, str] = {}
        documents: list[CitedDocument] = []
        sql_sources: list[SqlSource] = []
        for doc in result.documents:
            if doc.id not in mapping:
                self.docs += 1
                mapping[doc.id] = f"doc:{self.docs}"
                documents.append(CitedDocument(mapping[doc.id], doc.content))
        for source in result.sql_sources:
            if source.id not in mapping:
                self.sql += 1
                mapping[source.id] = f"sql:{self.sql}"
                sql_sources.append(SqlSource(mapping[source.id], source.kind, source.query, source.data_source_id))
        return mapping, documents, sql_sources


def join_parts(outcomes: Sequence[LegOutcome[PartResult]], *, language: str | None = None) -> JoinedAnswer:
    """Join the parts' outcomes, in order, into one answer (no LLM call)."""
    ids = _Ids()
    sections: list[str] = []
    citations: list[tuple[str, str]] = []
    documents: list[CitedDocument] = []
    sql_sources: list[SqlSource] = []
    structured_rows: list[StructuredRow] = []
    sub_answers: list[SubAnswer] = []
    degraded: list[str] = []

    for outcome in outcomes:
        shown_question = _resolve_pending(outcome.leg.text, language)
        heading = f"### {_heading(shown_question)}"
        result = outcome.result if outcome.status is LegStatus.OK else None
        if result is None:
            key = _MISSING_NOTE.get(outcome.status, "part_failed")
            sections.append(f"{heading}\n\n{note(key, language)}")
            sub_answers.append(SubAnswer(outcome.leg.id, shown_question, note(key, language), partial=True))
            degraded.append(f"part:{outcome.leg.id}")
            continue

        mapping, part_documents, part_sql = ids.remap(result)
        documents.extend(part_documents)
        sql_sources.extend(part_sql)
        part_rows = _structured_rows(result, mapping)
        structured_rows.extend(part_rows)

        has_prose = bool(result.answer.strip())
        empty = not has_prose and not part_rows
        if has_prose:
            body = _demote_headings(_rewrite_tags(result.answer, mapping))
            part_citations = tuple(
                dict.fromkeys((kind, f"{kind}:{num}") for kind, num in CITATION_TAG_RE.findall(body))
            )
            if not part_citations and not ANY_CITATION_TAG_RE.search(result.answer):
                # An untagged answer was written from all its passages; cite them for the part.
                part_citations = tuple(("doc", d.id) for d in part_documents)
        elif part_rows:
            body = _row_table(result, part_rows, language)
            part_citations = tuple(dict.fromkeys(("sql", r.sql_source_id) for r in part_rows if r.sql_source_id))
        else:
            body = note("part_empty", language)
            part_citations = ()
            degraded.append(f"part:{outcome.leg.id}")
        sections.append(f"{heading}\n\n{body}")
        citations.extend(part_citations)
        degraded.extend(result.degraded_sources)
        sub_answers.append(
            SubAnswer(
                outcome.leg.id,
                shown_question,
                body,
                tier=result.tier,
                execution_mode=result.execution_mode,
                citations=part_citations,
                partial=result.partial or empty,
            )
        )

    return JoinedAnswer(
        answer="\n\n".join(sections),
        citations=tuple(dict.fromkeys(citations)),
        documents=tuple(documents),
        sql_sources=tuple(sql_sources),
        structured_rows=tuple(structured_rows),
        sub_answers=tuple(sub_answers),
        partial=any(s.partial for s in sub_answers),
        degraded_sources=tuple(dict.fromkeys(degraded)),
    )


def _heading(text: str) -> str:
    """The part question on one line, capped, with Markdown escaped."""
    return _escape_markdown(" ".join((text or "").split())[:_MAX_HEADING_CHARS])


def _resolve_pending(text: str, language: str | None) -> str:
    """A part question with any unbound ``{sqN}`` placeholder shown as a readable reference.

    A task step that was skipped or timed out before the earlier answer it names
    could be bound keeps the raw ``{sqN}`` in its text. Shown verbatim it reads as
    stray ``{sq1}`` wiring, so each placeholder becomes the ``pending_reference``
    note in the answer language. Text with no placeholder (every compound part, and
    every task step that did run) is returned unchanged.
    """
    return _UNBOUND_PLACEHOLDER.sub(lambda _: note("pending_reference", language), text)


def _escape_markdown(text: str) -> str:
    """Text with Markdown and HTML syntax escaped, so it renders as written."""
    return _MARKDOWN_ACTIVE.sub(r"\\\1", defang(text))


def _demote_headings(body: str) -> str:
    """A prose part with its own headings demoted beneath the part's ``###`` title.

    An ATX heading keeps its text but its marker is pushed to at least level 4, so a
    part that opens with its own ``## Answer`` renders as a clean sub-heading of the
    part rather than the raw ``##`` an earlier escape left on screen, and can never
    render at or above a part heading's level. A setext underline is escaped so the
    line above it cannot become a top-level heading. Lines inside a fenced code
    block are left exactly as written: a ``#`` or ``---`` there is code, not a
    heading or a rule.
    """

    def _demote(match: re.Match[str]) -> str:
        indent, hashes = match.group(1), match.group(2)
        level = min(6, len(hashes) + _MIN_BODY_HEADING_LEVEL - 1)
        return f"{indent}{'#' * level}"

    out: list[str] = []
    fence = ""  # the fence character ('`' or '~') while inside a code block, else ""
    fence_len = 0
    for line in body.split("\n"):
        if fence:
            close = _CODE_FENCE_CLOSE_RE.match(line)
            if close and set(close.group(1)) == {fence} and len(close.group(1)) >= fence_len:
                fence, fence_len = "", 0
            out.append(line)
            continue
        opener = _CODE_FENCE_OPEN_RE.match(line)
        if opener is not None and not (opener.group(1)[0] == "`" and "`" in opener.group(2)):
            fence = opener.group(1)[0]
            fence_len = len(opener.group(1))
            out.append(line)
            continue
        line = _ATX_HEADING_PREFIX.sub(_demote, line)
        line = _SETEXT_UNDERLINE.sub(r"\1\\\2", line)
        out.append(line)
    return "\n".join(out)


def _rewrite_tags(answer: str, mapping: Mapping[str, str]) -> str:
    """The answer with its tags renumbered; a tag naming no source of this part is dropped.

    The text between tags is untrusted, so any ``[^`` left in it is broken up. A
    dropped tag leaves a space, so the text on its two sides cannot join into a
    new tag (``[[^zz:1]^doc:1]`` must not become ``[^doc:1]``).
    """
    out: list[str] = []
    last = 0
    for match in ANY_CITATION_TAG_RE.finditer(answer):
        out.append(defang(answer[last : match.start()]))
        known = CITATION_TAG_RE.fullmatch(match.group(0))
        source_id = f"{known.group(1)}:{known.group(2)}" if known else ""
        out.append(f"[^{mapping[source_id]}]" if source_id in mapping else " ")
        last = match.end()
    out.append(defang(answer[last:]))
    return "".join(out)


def _structured_rows(result: PartResult, mapping: Mapping[str, str]) -> list[StructuredRow]:
    """Every row of the part, tagged with its renumbered query id ('' when its source is unknown)."""
    rows: list[StructuredRow] = []
    uncited: list[tuple[int, object]] = []
    for index, row in enumerate(result.rows):
        source = _row_source(result, index)
        known = valid_sql_source_id(source) and source in mapping
        if not known:
            uncited.append((index, source))
        rows.append(StructuredRow(values=dict(row), sql_source_id=mapping[source] if known else ""))
    if uncited:
        # Once per part: a missing default source would otherwise log every row.
        first, first_source = uncited[0]
        logger.warning(
            "join_row_source_invalid",
            rows=len(uncited),
            first_row_index=first,
            row_source=repr(first_source)[:40] + ("" if result.row_sources else " (default)"),
        )
    return rows


def _row_source(result: PartResult, index: int) -> object:
    """Row ``index``'s query id: ``sql:1`` when the part names none, else its entry (``None`` past the end)."""
    if not result.row_sources:
        return "sql:1"
    return result.row_sources[index] if index < len(result.row_sources) else None


def _row_table(result: PartResult, rows: Sequence[StructuredRow], language: str | None) -> str:
    """The part's first rows as a Markdown table, each row cited by its query."""
    columns = list(result.columns) or list(dict.fromkeys(key for row in rows for key in row.values))
    shown = rows[: max_structured_rows()]
    header = [*columns, note("source_column", language)]
    lines = [
        "| " + " | ".join(_cell(c) for c in header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    for row in shown:
        tag = f"[^{row.sql_source_id}]" if row.sql_source_id else ""
        lines.append("| " + " | ".join([*(_cell(row.values.get(c, "")) for c in columns), tag]) + " |")
    if len(rows) > len(shown):
        lines.append("")
        lines.append(note("rows_truncated", language, shown=len(shown), total=len(rows)))
    return "\n".join(lines)


def _cell(value: object) -> str:
    """One table cell: one line, capped, pipes escaped, ``[^`` broken up."""
    text = "" if value is None else " ".join(str(value).split())[:MAX_CELL_LENGTH]
    return _escape_markdown(text)
