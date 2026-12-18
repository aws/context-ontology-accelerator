# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tier 1's ambiguous declines are typed: each existing ambiguity reason reads as its code, term and candidates.

The reasons come from the builders the matchers use (``matcher.base``) and the matchers' own literal declines, so a
change to a reason's wording breaks these tests instead of silently untyping the decline.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.ambiguity import Ambiguity, ambiguity_of, two_subjects
from coa_serve.tier1.matcher.base import ambiguity_reason, class_word_reason, shared_term_reason

pytestmark = pytest.mark.unit


def test_a_value_of_two_classes_reads_as_value_in_two_classes() -> None:
    reason = ambiguity_reason(
        "pets", {"http://x/onto#Genre": ["interest_genre"], "http://x/onto#Topic": ["interest_topic"]}
    )
    assert ambiguity_of(reason) == Ambiguity(
        "value_in_two_classes", "pets", ("Genre (interest_genre)", "Topic (interest_topic)")
    )


def test_a_phrase_two_definitions_share_reads_as_shared_phrase() -> None:
    reason = shared_term_reason("comedy housemate count", {"metric": ["a_count", "b_count"]})
    assert ambiguity_of(reason) == Ambiguity("shared_phrase", "comedy housemate count", ("a_count", "b_count"))
    mixed = shared_term_reason("mystery fans", {"metric": ["fans_metric"], "segment": ["fans"]})
    assert ambiguity_of(mixed) == Ambiguity("shared_phrase", "mystery fans", ("fans_metric", "fans"))


def test_a_class_word_that_is_a_value_reads_as_class_word_or_value() -> None:
    reason = class_word_reason("genre", ["Genre"], ["Topic"])
    assert ambiguity_of(reason) == Ambiguity("class_word_or_value", "genre", ("class Genre", "value of Topic"))


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("an intensity that may or may not cover the next value", Ambiguity("level_over_two_values")),
        (
            "two level words, 'sometimes' and 'love', lead one value",
            Ambiguity("two_level_words", "", ("sometimes", "love")),
        ),
        (
            "preset 'love' could modify 'genreFans' or 'otherGenreFans'",
            Ambiguity("level_word_target", "love", ("genreFans", "otherGenreFans")),
        ),
        (
            "'genreFans' or 'otherGenreFans' could take the value; the question names neither",
            Ambiguity("two_segments_take_value", "", ("genreFans", "otherGenreFans")),
        ),
        (
            "negation over 'X and Y' is ambiguous (neither, or not both?)",
            Ambiguity("negation_reach", "X and Y", ("neither", "not both")),
        ),
        (
            "a negation over 'X and Y' is ambiguous (neither, or not both?)",
            Ambiguity("negation_reach", "X and Y", ("neither", "not both")),
        ),
        (
            "'mystery': the words naming it are also another segment's level word",
            Ambiguity("shared_phrase", "mystery", ("mystery", "another segment's level word")),
        ),
        (
            "'love' names 'loveFans' and is a preset of 'genreFans'",
            Ambiguity("shared_phrase", "love", ("loveFans", "genreFans")),
        ),
        (
            "'genreFans': the preset 'love' also names another segment",
            Ambiguity("shared_phrase", "love", ("genreFans", "another segment")),
        ),
        (
            "'genreFans': the preset 'love' modifies another condition of the question",
            Ambiguity("level_word_target", "love", ("genreFans", "another condition")),
        ),
        (
            "'harbor books' are written side by side: a name and its noun, or two values?",
            Ambiguity("name_or_two_values", "harbor books", ("a name and its noun", "two values")),
        ),
        ("'1,5' could be more than one number", Ambiguity("number_reading", "1,5")),
        (
            "a negation whose reach over the next verb is unclear",
            Ambiguity("negation_reach", "", ("covers the next verb", "does not")),
        ),
        (
            "'usa' is excluded, but a negation over 'X and Y' is ambiguous (neither, or not both?)",
            Ambiguity("negation_reach", "X and Y", ("neither", "not both")),
        ),
        (
            "'love' could modify 'genreFans' or 'otherGenreFans'",
            Ambiguity("level_word_target", "love", ("genreFans", "otherGenreFans")),
        ),
    ],
)
def test_each_literal_ambiguous_decline_reads_as_its_code(reason: str, expected: Ambiguity) -> None:
    assert ambiguity_of(reason) == expected


def test_the_rule_based_clause_of_a_cascade_reason_decides() -> None:
    reason = ambiguity_reason("pets", {"Genre": ["g"], "Topic": ["t"]}) + "; then model declined: 'pets' is ambiguous"
    found = ambiguity_of(reason)
    assert found is not None and found.code == "value_in_two_classes"
    # The model's clause is read too, when the rule-based one is not ambiguity.
    assert ambiguity_of(
        "unrecognised term 'x'; then an intensity that may or may not cover the next value"
    ) == Ambiguity("level_over_two_values")


@pytest.mark.parametrize(
    "reason",
    [
        "unrecognised term 'comdy'",
        "unsupported term 'or'",
        "'last month' changes the fact in a way no condition expresses",
        "the question names no catalog value or segment",
        "model declined: The question is ambiguous",
        "",
    ],
)
def test_a_decline_that_is_not_ambiguity_reads_as_none(reason: str) -> None:
    assert ambiguity_of(reason) is None


def test_two_subjects_and_the_detail_form() -> None:
    assert two_subjects(["housemate", "otherHousemate"]).as_detail() == {
        "code": "two_subjects",
        "term": "",
        "candidates": ["housemate", "otherHousemate"],
    }


@pytest.mark.parametrize(
    "note",
    [
        " (values for genre exceed SERVE_GRAPH_VALUE_LIMIT (500))",
        " (values for a exceed X (5); values for b exceed X (5))",
    ],
)
def test_the_real_value_note_with_nested_brackets_does_not_untype_a_reason(note: str) -> None:
    for reason in (
        "'x' names 2 segments (a, b); the question does not say which",
        "an intensity that may or may not cover the next value",
        "'us' is excluded, but a negation over 'X and Y' is ambiguous (neither, or not both?)",
    ):
        assert ambiguity_of(reason + note) == ambiguity_of(reason) is not None


def test_a_number_reading_names_its_term_when_the_reason_names_the_field_first() -> None:
    assert ambiguity_of("'min_score': '1,5' could be more than one number") == Ambiguity("number_reading", "1,5")


def test_a_value_note_after_the_reason_does_not_untype_it() -> None:
    reason = (
        ambiguity_reason("pets", {"Genre": ["g"], "Topic": ["t"]}) + " (interest_genre has more values than were read)"
    )
    found = ambiguity_of(reason)
    assert found is not None and found.code == "value_in_two_classes" and found.term == "pets"


def test_several_shared_terms_type_the_first_and_drop_the_cut_count() -> None:
    first = shared_term_reason("a b", {"metric": ["x", "y"]})
    second = shared_term_reason("c d", {"segment": ["s1", "s2"]})
    assert ambiguity_of(f"{first}; {second}") == Ambiguity("shared_phrase", "a b", ("x", "y"))
    many = shared_term_reason("t", {"metric": [f"m{i:02d}" for i in range(12)]})
    found = ambiguity_of(many)
    assert found is not None and len(found.candidates) == 8 and not any("more" in c for c in found.candidates)
