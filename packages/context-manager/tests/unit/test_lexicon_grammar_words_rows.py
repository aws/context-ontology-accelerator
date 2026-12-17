# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""grammar_words.tsv rows are validated where they are read, naming the file and its line; cells are lower-cased.

The file is the language's closed-class words only: no schema element or domain noun, which come from the
namespace's catalog and member space."""

from __future__ import annotations

import shutil
from importlib import resources

import pytest
from coa_serve.tier1 import lexicon

pytestmark = pytest.mark.unit


def test_rows_group_by_table_and_key_in_file_order():
    rows = [["cue", "and", "and"], ["cue", "and", "plus"], ["keep", "-", "of"]]
    assert lexicon.group_grammar_words(rows, "en") == {"cue": {"and": ("and", "plus")}, "keep": {"-": ("of",)}}


@pytest.mark.parametrize(
    "row, fragment",
    [(["cue", "and"], "3 columns"), (["cue", "and", "x", "y"], "3 columns"), (["cue", "", "x"], "empty")],
)
def test_malformed_row_names_the_language_and_row(row, fragment):
    with pytest.raises(ValueError, match=fragment) as err:
        lexicon.group_grammar_words([["keep", "-", "of"], row], "en")
    assert "'en'" in str(err.value) and "row 2" in str(err.value)


def test_duplicate_row_is_an_error():
    with pytest.raises(ValueError, match="duplicate"):
        lexicon.group_grammar_words([["cue", "and", "plus"], ["cue", "and", "plus"]], "en")


def test_an_error_names_the_file_line_past_comments_and_blank_lines():
    text = "# header\n# more\n\ncue\tand\tand\n\n# note\ncue\tand\n"
    with pytest.raises(ValueError, match="3 columns") as err:
        lexicon.parse_grammar_words(text, "en")
    assert "grammar_words.tsv line 7" in str(err.value)


def test_cells_are_lower_cased_so_a_reader_upper_cases_terminal_names_itself():
    assert lexicon.parse_grammar_words("word_class\tGLUE\tOf\n", "en") == {"word_class": {"glue": ("of",)}}


def test_an_unknown_table_is_an_error_naming_its_line():
    with pytest.raises(ValueError, match="unknown table 'comparitive'") as err:
        lexicon.parse_grammar_words("cue\tand\tand\ncomparitive\tgt\tover\n", "en")
    assert "line 2" in str(err.value)


def test_a_byte_order_mark_is_not_part_of_the_first_table():
    assert lexicon.parse_grammar_words("\ufeffcue\tand\tand\n", "en") == {"cue": {"and": ("and",)}}


@pytest.mark.parametrize(
    "line, fragment",
    [("cue\tand\tand\t", "got 4"), ("cue\t-\t", "empty cell"), ("\tand\tand", "empty cell"), ("cue\tand\tand\r", "")],
)
def test_edge_cells_are_validated_not_stripped_away(line, fragment):
    if not fragment:
        assert lexicon.parse_grammar_words(line + "\n", "en") == {"cue": {"and": ("and",)}}
        return
    with pytest.raises(ValueError, match=fragment):
        lexicon.parse_grammar_words(line + "\n", "en")


DOMAIN_WORDS = {"customer", "customers", "order", "orders", "store", "stores", "spend", "returns", "age"}


def test_the_shipped_file_has_every_table_the_grammar_reads():
    words = lexicon.load("en").grammar_words
    assert set(words) == lexicon.GRAMMAR_TABLES
    assert words["cue"]["and"][0] == "and"
    assert "-" in words["keep"] and "glue" in words["word_class"]
    assert words["comparative"]["gt"] and words["postfix"]["gte"]


def test_the_shipped_file_names_no_schema_element_or_domain_noun():
    cells = [
        (table, key, word)
        for table, keys in lexicon.load("en").grammar_words.items()
        for key, ws in keys.items()
        for word in ws
    ]
    assert not [c for c in cells if any("." in part for part in c)]
    assert not [c for c in cells if set(f"{c[1]} {c[2]}".split()) & DOMAIN_WORDS]


def test_the_shipped_file_writes_its_keys_lower_case():
    text = resources.files(lexicon).joinpath("en", "grammar_words.tsv").read_text(encoding="utf-8")
    rows = [ln.split("\t") for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    assert [r for r in rows if r[1] != r[1].lower()] == []
    assert "lower-cased" in "".join(ln for ln in text.splitlines() if ln.startswith("#"))


@pytest.mark.parametrize("damage", ["missing member_nouns.txt", "invalid grammar_words.tsv"])
def test_a_partial_or_invalid_language_folder_is_not_available(tmp_path, monkeypatch, damage):
    root = tmp_path / "lexicon"
    shutil.copytree(resources.files(lexicon).joinpath("en"), root / "zz")
    if damage.startswith("missing"):
        (root / "zz" / "member_nouns.txt").unlink()
    else:
        (root / "zz" / "grammar_words.tsv").write_text("comparitive\tgt\tover\n", encoding="utf-8")
    monkeypatch.setattr(lexicon.resources, "files", lambda _package: root)
    assert (root / "zz" / "model.txt").is_file() and (root / "zz" / "grammar_words.tsv").is_file()
    assert not lexicon.available("zz")


@pytest.mark.parametrize("lang", ["__init__.py", "en/model.txt", "..", "fr", ""])
def test_a_language_naming_no_lexicon_folder_is_not_available(lang):
    assert not lexicon.available(lang)
