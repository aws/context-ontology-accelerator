# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the generic latest-document recency lever (Fix 4).

These fail without ``document_recency``: the newest document of a series is not
boosted, an ordinary question is wrongly reordered, or periods do not parse.
"""

from __future__ import annotations

import pytest
from coa_serve.tier3.document_recency import (
    document_series_key,
    parse_document_period,
    prioritize_latest_documents,
    wants_latest_document,
)
from coa_serve.tier3.vector_retriever import ChunkResult

pytestmark = pytest.mark.unit


def _chunk(name: str, cid: str = "c", text: str = "t", score: float = 1.0) -> ChunkResult:
    return ChunkResult(
        chunk_id=cid,
        text=text,
        source_doc=name,
        relevance_score=score,
        source_doc_name=name,
    )


@pytest.mark.parametrize(
    "query,expected",
    [
        ("gross margin in the most recent 10-Q report", True),
        ("what was reported in their latest 10-Q", True),
        ("the newest quarterly filing", True),
        ("effective tax rate in the latest quarter", True),
        ("the current report for the period", True),
        # Non-recency: ordinary and tricky negatives.
        ("what is the current ratio", False),
        ("current assets at year end", False),
        ("when did oil prices last reach that level", False),
        ("total revenue for 2023", False),
        ("", False),
    ],
)
def test_wants_latest_document(query, expected):
    assert wants_latest_document(query) is expected


@pytest.mark.parametrize(
    "name,expected",
    [
        ("report__2023_Q3_ACME.pdf", 2023 * 10000 + 9 * 100),
        ("report__2023_Q1_ACME.pdf", 2023 * 10000 + 3 * 100),
        ("report-2022-Q4.pdf", 2022 * 10000 + 12 * 100),
        ("filing_Q2_2021.pdf", 2021 * 10000 + 6 * 100),
        ("doc-2023-05-14.txt", 2023 * 10000 + 5 * 100 + 14),
        ("summary_2023_07.pdf", 2023 * 10000 + 7 * 100),
        ("brief-March-2020.pdf", 2020 * 10000 + 3 * 100),
        ("annual_2019.pdf", 2019 * 10000),
        ("Report 2023-12.pdf", 2023 * 10000 + 12 * 100),
        ("Report 2023-11.pdf", 2023 * 10000 + 11 * 100),
        ("ACME_202312.pdf", 2023 * 10000 + 12 * 100),
        ("ACME_20231205.pdf", 2023 * 10000 + 12 * 100 + 5),
        ("doc 2023-03.pdf", 2023 * 10000 + 3 * 100),
        ("notes_no_date.txt", None),
        ("part_1234_catalog.pdf", None),  # 1234 is not a 1900-2099 year
    ],
)
def test_parse_document_period(name, expected):
    assert parse_document_period(name) == expected


def test_quarter_order_within_year():
    assert parse_document_period("x_2023_Q3.pdf") > parse_document_period("x_2023_Q1.pdf")


def test_year_only_sorts_before_dated_same_year():
    assert parse_document_period("x_2023.pdf") < parse_document_period("x_2023_Q1.pdf")


def test_series_key_groups_same_series_across_periods():
    a = document_series_key("sec10q__2023_Q3_NVDA.pdf")
    b = document_series_key("sec10q__2022_Q3_NVDA.pdf")
    assert a == b and a != ""


def test_series_key_separates_distinct_entities():
    assert document_series_key("sec10q__2023_Q3_NVDA.pdf") != document_series_key("sec10q__2023_Q3_MSFT.pdf")


def test_series_key_undated_is_its_own_group():
    assert document_series_key("notes.txt") == document_series_key("notes.txt")
    assert document_series_key("notes.txt") != document_series_key("other.txt")


def test_prioritize_boosts_newest_document_of_series():
    # Older filing ranked first by similarity; newest should lead under latest-intent.
    chunks = [
        _chunk("report__2022_Q3_ACME.pdf", cid="old"),
        _chunk("report__2023_Q3_ACME.pdf", cid="new"),
        _chunk("report__2021_Q3_ACME.pdf", cid="older"),
    ]
    out = prioritize_latest_documents(chunks, "gross margin in the most recent 10-Q")
    assert out[0].chunk_id == "new"
    # Nothing dropped — still a permutation of the input.
    assert sorted(c.chunk_id for c in out) == ["new", "old", "older"]


def test_prioritize_keeps_historical_chunks_present():
    chunks = [
        _chunk("f__2023_Q1_ACME.pdf", cid="new"),
        _chunk("f__2020_Q1_ACME.pdf", cid="hist"),
    ]
    out = prioritize_latest_documents(chunks, "latest filing and how it compares historically")
    assert {c.chunk_id for c in out} == {"new", "hist"}
    assert out[0].chunk_id == "new"


def test_prioritize_noop_without_latest_intent():
    chunks = [_chunk("f__2022_Q3_ACME.pdf", cid="a"), _chunk("f__2023_Q3_ACME.pdf", cid="b")]
    out = prioritize_latest_documents(chunks, "what was revenue in 2022")
    assert [c.chunk_id for c in out] == ["a", "b"]


def test_prioritize_noop_when_no_period_parses():
    chunks = [_chunk("notes_a.txt", cid="a"), _chunk("notes_b.txt", cid="b")]
    out = prioritize_latest_documents(chunks, "the most recent note")
    assert [c.chunk_id for c in out] == ["a", "b"]


def test_prioritize_leaves_undated_series_in_place():
    # One dated series (boosted) alongside an undated doc (never demoted below peers).
    chunks = [
        _chunk("f__2021_Q1_ACME.pdf", cid="old"),
        _chunk("readme.txt", cid="undated"),
        _chunk("f__2023_Q1_ACME.pdf", cid="new"),
    ]
    out = prioritize_latest_documents(chunks, "the latest ACME report")
    assert out[0].chunk_id == "new"
    assert {c.chunk_id for c in out} == {"old", "undated", "new"}


def test_cross_entity_each_series_keeps_its_newest():
    chunks = [
        _chunk("f__2022_Q3_NVDA.pdf", cid="nvda_old"),
        _chunk("f__2023_Q3_NVDA.pdf", cid="nvda_new"),
        _chunk("f__2023_Q3_MSFT.pdf", cid="msft_new"),
        _chunk("f__2022_Q3_MSFT.pdf", cid="msft_old"),
    ]
    out = prioritize_latest_documents(chunks, "the most recent filing")
    # Each series' newest takes that series' best-ranked slot; series keep their slots.
    assert [c.chunk_id for c in out] == ["nvda_new", "nvda_old", "msft_new", "msft_old"]


def test_dated_singletons_do_not_move():
    chunks = [
        _chunk("ACME 10-Q Q3 2024.pdf", cid="q3"),
        _chunk("ACME 10-Q Q2 2024.pdf", cid="q2"),
        _chunk("Glossary.pdf", cid="gloss"),
        _chunk("Board minutes 2019.pdf", cid="minutes"),
        _chunk("Press release 2015-06-01.pdf", cid="press"),
    ]
    out = prioritize_latest_documents(chunks, "the most recent 10-Q")
    assert [c.chunk_id for c in out] == ["q3", "q2", "gloss", "minutes", "press"]


def test_a_series_newest_document_takes_its_best_ranked_slot():
    chunks = [
        _chunk("Glossary.pdf", cid="gloss"),
        _chunk("f__2022_Q3_ACME.pdf", cid="old"),
        _chunk("Board minutes 2019.pdf", cid="minutes"),
        _chunk("f__2023_Q3_ACME.pdf", cid="new"),
    ]
    out = prioritize_latest_documents(chunks, "the latest ACME filing")
    assert [c.chunk_id for c in out] == ["gloss", "new", "minutes", "old"]
