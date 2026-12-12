# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the code-point repair applied to a PDF's extracted text layer."""

import json
import logging
import pathlib

import pytest
from coa_sources.documents.preprocessing.pdf_text_layer import normalize_pdf_text_layer

pytestmark = pytest.mark.unit

_FIXTURES = pathlib.Path(__file__).parent / "fixtures"
_KANGXI_RADICALS = range(0x2F00, 0x2FD6)
_SUPPLEMENT_RADICALS = range(0x2E80, 0x2EF4)


def _all_scalar_values() -> str:
    """Every Unicode scalar value (no surrogates), in code-point order."""
    return "".join(chr(cp) for cp in range(0x110000) if not 0xD800 <= cp <= 0xDFFF)


# The table from the bug report: what the source text holds, and what pdfminer returned.
@pytest.mark.parametrize(
    ("extracted", "source"),
    [
        ("\u2f64", "\u7528"),  # ⽤ -> 用
        ("\u2f12", "\u529b"),  # ⼒ -> 力
        ("\u2f00", "\u4e00"),  # ⼀ -> 一
        ("\u2f49", "\u6708"),  # ⽉ -> 月
        ("\u2f42", "\u6587"),  # ⽂ -> 文
        ("\u0001", " "),
    ],
)
def test_normalize_pdf_text_layer_issue_table_returns_source_characters(extracted, source):
    assert normalize_pdf_text_layer(extracted) == source


def test_normalize_pdf_text_layer_issue_pdf_first_line_matches_pdfium_actual_text():
    # pdfminer's first line of kx-ja.pdf, and PDFium's reading of the same line,
    # which follows the PDF's /ActualText spans (both quoted in the issue).
    pdfminer = "業務⽤空調機\x01KX\x01シリーズ\x01仕様と点検記録"
    assert normalize_pdf_text_layer(pdfminer) == "業務用空調機 KX シリーズ 仕様と点検記録"


def test_normalize_pdf_text_layer_supplement_radicals_return_common_kanji():
    # HeadlessChrome 156 with Hiragino Sans writes 長, 西 and 青 under CJK Radicals
    # Supplement code points, which NFKC does not map. pdfminer read
    # "長野 西日本 食品 青森" printed by that producer as this.
    assert normalize_pdf_text_layer("⻑野\x01⻄⽇本\x01⾷品\x01⻘森") == "長野 西日本 食品 青森"


def test_normalize_pdf_text_layer_producer_round_trip_returns_every_printed_ideograph():
    """Every ideograph Unicode lists as a radical's equivalent, printed by Chrome and read by pdfminer."""
    fixture = json.loads((_FIXTURES / "chrome156-hiragino-radicals-pdfminer.json").read_text("utf-8"))
    printed = fixture["printed"].split()
    assert len(printed) == 307
    assert any("\u2e80" <= c <= "\u2fdf" for c in fixture["extracted"])  # the fixture really holds radicals
    # pdfminer breaks lines elsewhere than the page did, so compare the space-separated tokens.
    assert normalize_pdf_text_layer(fixture["extracted"]).split() == printed


@pytest.mark.parametrize(("radical", "drawn_as"), [("\u2eab", "\u7f52"), ("\u2ecf", "\u961d")])
def test_normalize_pdf_text_layer_radical_drawn_unlike_unicode_equivalent_returns_glyph(radical, drawn_as):
    # ⺫ is drawn 罒 (Unicode lists 目) and ⻏ is drawn 阝 (Unicode lists 邑).
    assert normalize_pdf_text_layer(radical) == drawn_as


def test_normalize_pdf_text_layer_both_radical_blocks_match_unicode_data_file():
    """Both blocks match EquivalentUnifiedIdeograph-18.0.0.txt, copied unchanged from unicode.org."""
    expected: dict[int, str] = {}
    for line in (_FIXTURES / "EquivalentUnifiedIdeograph-18.0.0.txt").read_text("utf-8").splitlines():
        fields = line.split("#", 1)[0].split(";")
        if len(fields) != 2:
            continue
        first, _, last = fields[0].strip().partition("..")
        for cp in range(int(first, 16), int(last or first, 16) + 1):
            if cp in _SUPPLEMENT_RADICALS or cp in _KANGXI_RADICALS:
                expected[cp] = chr(int(fields[1], 16))
    assert len(expected) == 114 + 214
    # The glyph, not Unicode's 目 and 邑: see the round-trip test above.
    expected[0x2EAB] = "\u7f52"  # 罒
    expected[0x2ECF] = "\u961d"  # 阝

    actual = {cp: normalize_pdf_text_layer(chr(cp)) for cp in (*_SUPPLEMENT_RADICALS, *_KANGXI_RADICALS)}
    assert {cp: out for cp, out in actual.items() if out != chr(cp)} == expected


# U+31D0 CJK STROKE H has a Unicode equivalent (一) but the strokes block is left out.
@pytest.mark.parametrize("cp", [0x0000, 0x0002, 0x001F, 0x2E7F, 0x2E80, 0x2E9A, 0x2EF4, 0x2EFF, 0x2FD6, 0x2FDF, 0x31D0])
def test_normalize_pdf_text_layer_code_point_outside_repaired_set_is_unchanged(cp):
    assert normalize_pdf_text_layer(chr(cp)) == chr(cp)


def test_normalize_pdf_text_layer_text_without_radicals_or_u0001_is_unchanged():
    """Nothing else changes: full-width letters and digits, compatibility ideographs, other controls."""
    repaired_sources = {chr(0x0001)} | {
        chr(cp) for cp in (*_SUPPLEMENT_RADICALS, *_KANGXI_RADICALS) if normalize_pdf_text_layer(chr(cp)) != chr(cp)
    }
    untouched = "".join(c for c in _all_scalar_values() if c not in repaired_sources)
    assert normalize_pdf_text_layer(untouched) == untouched
    # Each of these changes under NFKC; 朗 is the compatibility ideograph U+F929.
    assert normalize_pdf_text_layer("ＫＸ－４０（ｋＷ）①ｶﾅ\uf929") == "ＫＸ－４０（ｋＷ）①ｶﾅ\uf929"


def test_normalize_pdf_text_layer_radical_meant_as_radical_is_replaced_too():
    # The documented trade-off: the text layer cannot say which radicals are real.
    assert normalize_pdf_text_layer("部首 ⺅（にんべん）") == "部首 亻（にんべん）"


def test_normalize_pdf_text_layer_applied_twice_equals_once_over_every_code_point():
    once = normalize_pdf_text_layer(_all_scalar_values())
    assert normalize_pdf_text_layer(once) == once


def test_normalize_pdf_text_layer_repair_logs_file_and_count(caplog):
    with caplog.at_level(logging.INFO):
        normalize_pdf_text_layer("業務⽤\x01⻑野", filename="kx-ja.pdf")
        normalize_pdf_text_layer("業務用 長野", filename="clean.pdf")
    records = [r for r in caplog.records if r.getMessage() == "Repaired CJK radicals and U+0001 in a PDF text layer"]
    assert [(r.doc_filename, r.repaired_code_points) for r in records] == [("kx-ja.pdf", 3)]
