# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve the newest document of a series when a question asks for the latest one.

A question that asks for the *latest*, *most recent* or *newest* document of an
entity ("gross margin in the most recent 10-Q", "the latest quarterly report")
is only answered correctly from the newest matching document. Vector retrieval
ranks purely by semantic similarity, so an older filing whose wording happens to
match the question can outrank the newest one, and the answer is drawn from the
wrong period.

This module is a generic, source-agnostic recency lever with no knowledge of any
specific corpus:

* :func:`wants_latest_document` detects the recency intent from the question text
  alone (plain English recency adjectives).
* :func:`parse_document_period` parses a period or date from a document's own
  title/metadata (ISO date, year+quarter, year+month, month-name+year, or a bare
  year), returning a sortable key, or ``None`` when nothing parses.
* :func:`document_series_key` groups documents that are the same series across
  periods (the title with its period token removed).
* :func:`prioritize_latest_documents` stably reorders retrieved chunks so that,
  within each series that has a parseable period, the newest document's chunks
  lead. It is a *boost*, never a filter: nothing is dropped, so a question that
  also needs historical context still sees it. A series whose documents carry no
  parseable period is left exactly as it was — when nothing can be parsed, the
  function changes nothing.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

# Recency adjectives that unambiguously ask for the newest document. "current" is
# included only when it qualifies a document/period noun, because on its own it is
# a common financial term ("current ratio", "current assets") that does not ask
# for the newest filing. "last" is deliberately excluded: "when did X last reach Y"
# asks about an event, not about picking the latest document.
_RECENCY_RE = re.compile(
    r"\b(?:most[\s-]+recent|latest|newest|up[\s-]+to[\s-]+date)\b"
    r"|\bcurrent\b(?=[\w\s]{0,20}\b(?:report|filing|quarter|period|document|"
    r"statement|10[\s-]?q|10[\s-]?k|edition|version)\b)",
    re.IGNORECASE,
)

# A four-digit calendar year, constrained to 1900-2099 so arbitrary numbers in a
# title (part numbers, counts) are not mistaken for a period.
_YEAR = r"(?:19|20)\d{2}"

# Token boundaries that treat an underscore as a separator (``\b`` does not, so
# ``2023_Q3`` would not bound on ``\b``). A match may not sit inside a longer run
# of letters or digits, but underscores, spaces, dots, hyphens, slashes and the
# string ends all count as boundaries.
_LB = r"(?<![0-9A-Za-z])"
_RB = r"(?![0-9A-Za-z])"

# Period patterns, most specific first; the first that matches wins so a
# year+quarter title is never also read as a bare year. Each exposes the year and,
# where present, the finer field. Separators between the fields are optional and
# may be any of space, underscore, hyphen, dot or slash.
_SEP = r"[\s._/-]?"
# A full date needs a two-digit month and day and the same separator (or none) on
# both sides, so a year-month title ("2023-12", "202312") is never read as a date.
_ISO_DATE_RE = re.compile(rf"{_LB}({_YEAR})([-_./ ]?)(0[1-9]|1[0-2])\2(0[1-9]|[12]\d|3[01]){_RB}")
_YEAR_QUARTER_RE = re.compile(rf"{_LB}({_YEAR}){_SEP}[qQ]([1-4]){_RB}")
_QUARTER_YEAR_RE = re.compile(rf"{_LB}[qQ]([1-4]){_SEP}({_YEAR}){_RB}")
_YEAR_MONTH_RE = re.compile(rf"{_LB}({_YEAR}){_SEP}(0?[1-9]|1[0-2]){_RB}")
_MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_MONTH_ABBR = {m[:3]: i + 1 for i, m in enumerate(_MONTHS)}
_MONTH_FULL = {m: i + 1 for i, m in enumerate(_MONTHS)}
_MONTH_NAME_YEAR_RE = re.compile(rf"{_LB}([A-Za-z]{{3,9}}){_SEP}({_YEAR}){_RB}")
_BARE_YEAR_RE = re.compile(rf"{_LB}({_YEAR}){_RB}")


def wants_latest_document(query: str | None) -> bool:
    """Whether ``query`` asks for the latest/most-recent/newest document.

    Matches plain recency wording only, so an ordinary question is never treated
    as a recency question.
    """
    return bool(query) and _RECENCY_RE.search(query) is not None


def _match_period(name: str) -> tuple[int, int, int] | None:
    """Return ``(sort_key, start, end)`` for the period in ``name``, or ``None``.

    ``sort_key`` is a single comparable integer ``YYYYMMDD`` with unknown finer
    fields set to zero (a quarter maps to its last month, so Q1<Q2<Q3<Q4 and a
    year-only title sorts before any dated title of the same year). ``start`` and
    ``end`` bound the matched substring so the caller can strip it for the series
    key. The most specific pattern that matches wins.
    """
    m = _ISO_DATE_RE.search(name)
    if m:
        year, month, day = int(m.group(1)), int(m.group(3)), int(m.group(4))
        return year * 10000 + month * 100 + day, m.start(), m.end()
    m = _YEAR_QUARTER_RE.search(name)
    if m:
        year, quarter = int(m.group(1)), int(m.group(2))
        return year * 10000 + (quarter * 3) * 100, m.start(), m.end()
    m = _QUARTER_YEAR_RE.search(name)
    if m:
        quarter, year = int(m.group(1)), int(m.group(2))
        return year * 10000 + (quarter * 3) * 100, m.start(), m.end()
    m = _YEAR_MONTH_RE.search(name)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        return year * 10000 + month * 100, m.start(), m.end()
    m = _MONTH_NAME_YEAR_RE.search(name)
    if m:
        token = m.group(1).lower()
        month = _MONTH_FULL.get(token) or _MONTH_ABBR.get(token[:3])
        if month is not None:
            year = int(m.group(2))
            return year * 10000 + month * 100, m.start(), m.end()
    m = _BARE_YEAR_RE.search(name)
    if m:
        return int(m.group(1)) * 10000, m.start(), m.end()
    return None


def parse_document_period(name: str | None) -> int | None:
    """Return a sortable period key for a document title, or ``None`` if none parses."""
    if not name:
        return None
    matched = _match_period(name)
    return matched[0] if matched else None


def document_series_key(name: str | None) -> str:
    """Identity shared by the same document series across periods.

    The title with its period token removed, lowercased, with separators and the
    file extension collapsed, so ``report__2023_Q3_ACME.pdf`` and
    ``report__2022_Q1_ACME.pdf`` share a key while a different entity does not. A
    title with no parseable period returns its own normalized form, so it only
    ever groups with an identical title.
    """
    if not name:
        return ""
    base = name.rsplit(".", 1)[0] if "." in name else name
    matched = _match_period(base)
    if matched:
        _, start, end = matched
        base = base[:start] + base[end:]
    return re.sub(r"[\s._/-]+", " ", base).strip().lower()


def _default_name_of(chunk: Any) -> str:
    """Document title for a chunk: ``source_doc_name``, then ``label``, then ``source_doc``."""
    for attr in ("source_doc_name", "label", "source_doc"):
        value = getattr(chunk, attr, "")
        if isinstance(value, str) and value.strip():
            return value
    return ""


def prioritize_latest_documents[T](
    chunks: Sequence[T],
    query: str | None,
    *,
    name_of: Callable[[T], str] = _default_name_of,
) -> list[T]:
    """Within each multi-period series, move the newest document's chunks ahead of its older ones.

    When ``query`` does not ask for the latest document, the input order is returned
    unchanged. Otherwise, for every series whose chunks span two or more distinct
    periods, that series' chunks are reordered so the newest period's chunks come
    first, and the series keeps exactly the slots its chunks already held: the
    series' best-ranked slot now holds its newest document. Every other chunk (an
    undated one, a dated document alone in its series, a series with one period)
    keeps its own slot, so relevance order across series is kept and an unrelated
    old document is never promoted. Nothing is dropped.
    """
    items = list(chunks)
    if not wants_latest_document(query) or len(items) < 2:
        return items
    periods: list[int | None] = []
    series: list[str] = []
    distinct: dict[str, set[int]] = {}
    for item in items:
        name = name_of(item)
        period = parse_document_period(name)
        key = document_series_key(name)
        periods.append(period)
        series.append(key)
        if period is not None:
            distinct.setdefault(key, set()).add(period)
    multi = {key for key, found in distinct.items() if len(found) >= 2}
    if not multi:
        return items
    out = list(items)
    for key in multi:
        slots = [i for i, k in enumerate(series) if k == key and periods[i] is not None]
        # Newest period first; within a period, and for ties, the original order.
        ordered = sorted(slots, key=lambda i: (-(periods[i] or 0), i))
        for slot, source in zip(slots, ordered, strict=True):
            out[slot] = items[source]
    return out
