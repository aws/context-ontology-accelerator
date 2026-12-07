# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph side: the binder reads one level of grouping into segmentGroups, deterministically.

The rules for exclusions, brackets and connectives: only brackets that contain a connective are structural; other
parentheticals keep the flat reading; a stored label wins over structure. No answer a flat question gets may change:
only grouped questions such as "A or B but not C" move from a decline to a call, and each grouping decline carries
its name as its code.
"""

from __future__ import annotations

import json

import pytest
from coa_serve.tier1.graph.binder import BoundCall, GraphDecline, bind
from coa_serve.tier1.graph.catalog import parse_catalog
from coa_serve.tier1.graph.labels import LabelIndex

from .graph_tier1_fakes import CATALOG_BODY, ID, demo_rows

pytestmark = pytest.mark.unit

CATALOG = parse_catalog(CATALOG_BODY)
INDEX = LabelIndex.from_rows(CATALOG.segments, demo_rows(CATALOG.segments))


def _condition(kind: str, target: str, score: float, **extra) -> dict:
    return {"segment": f"{kind}Affinity", "params": {kind: f"{ID}{kind}/{target}", "minScore": score}, **extra}


YOUTUBE_08, SPORTS_05 = _condition("app", "youtube", 0.8), _condition("genre", "sports", 0.5)
NOT_NEWS_05 = _condition("genre", "news", 0.5, polarity="exclude")
NOT_COMEDY_05 = _condition("genre", "comedy", 0.5, polarity="exclude")

# The grouped call combines alternatives with a thresholded exclusion.
Q2_WIRE = {
    "entity": "household",
    "metrics": ["member_count"],
    "segmentLogic": "AND",
    "segments": [NOT_NEWS_05],
    "segmentGroups": [{"logic": "OR", "segments": [YOUTUBE_08, SPORTS_05]}],
}


def _call(question: str) -> dict:
    result = bind(question, CATALOG, INDEX)
    assert isinstance(result, BoundCall), result
    return json.loads(json.dumps(result.call))


def _decline(question: str) -> GraphDecline:
    result = bind(question, CATALOG, INDEX)
    assert isinstance(result, GraphDecline), result
    return result


class TestQ2Binds:
    def test_grouped_conditions_bind_to_the_expected_call(self):
        """The question "A or B but not C" reads as (A or B) and not C."""
        q = "How many households have YouTube above 0.8 or sports above 0.5 but not news above 0.5?"
        assert _call(q) == Q2_WIRE

    def test_the_bracketed_q2_binds_to_the_same_call(self):
        q = "How many households have (YouTube above 0.8 or sports above 0.5) and not news above 0.5?"
        assert _call(q) == Q2_WIRE

    def test_a_and_not_b_or_c_binds_with_the_exclusion_inside_the_and_group(self):
        q = "How many households have (YouTube above 0.8 and not news above 0.5) or sports above 0.5?"
        assert _call(q) == {
            "entity": "household",
            "metrics": ["member_count"],
            "segmentLogic": "OR",
            "segments": [SPORTS_05],
            "segmentGroups": [{"logic": "AND", "segments": [YOUTUBE_08, NOT_NEWS_05]}],
        }

    def test_each_separately_negated_exclusion_is_its_own_top_level_segment(self):
        """The served form of an exclusion: "but not C and not D" is two excluded top-level segments."""
        q = (
            "How many households have YouTube above 0.8 or sports above 0.5"
            " but not news above 0.5 and not comedy above 0.5?"
        )
        assert _call(q) == {**Q2_WIRE, "segments": [NOT_NEWS_05, NOT_COMEDY_05]}

    def test_a_positive_group_after_an_exclusion_is_one_more_and_item(self):
        """As today's flat "A and not C and D": each exclusion carries its own negation; the group is positive."""
        q = (
            "How many households have YouTube above 0.8 and not news above 0.5"
            " and (sports above 0.5 or comedy above 0.5)?"
        )
        assert _call(q) == {
            "entity": "household",
            "metrics": ["member_count"],
            "segmentLogic": "AND",
            "segments": [YOUTUBE_08, NOT_NEWS_05],
            "segmentGroups": [{"logic": "OR", "segments": [SPORTS_05, _condition("genre", "comedy", 0.5)]}],
        }

    def test_two_groups_and_nothing_else_bind(self):
        q = "How many households have (YouTube above 0.8 or sports above 0.5) and (news above 0.5 or comedy above 0.5)?"
        news, comedy = _condition("genre", "news", 0.5), _condition("genre", "comedy", 0.5)
        assert _call(q)["segmentGroups"] == [
            {"logic": "OR", "segments": [YOUTUBE_08, SPORTS_05]},
            {"logic": "OR", "segments": [news, comedy]},
        ]


class TestFlatQuestionsAreUnchanged:
    def test_a_flat_and_with_an_exclusion_binds_as_today(self):
        q = "How many households have YouTube above 0.8 and sports above 0.5 but not news above 0.5?"
        assert _call(q) == {
            "entity": "household",
            "metrics": ["member_count"],
            "segments": [YOUTUBE_08, SPORTS_05, NOT_NEWS_05],
        }

    def test_unbracketed_and_mixed_with_or_still_declines_as_today(self):
        decline = _decline("How many households have YouTube above 0.8 and sports above 0.5 or news above 0.5?")
        assert decline.reason == "the question mixes AND and OR; ask one at a time"

    @pytest.mark.parametrize(
        "question",
        [
            "How many households (YouTube above 0.8)?",  # from the phrasing set
            "How many households have (YouTube above 0.8) and sports above 0.5 or news above 0.5?",
        ],
    )
    def test_a_parenthetical_without_a_connective_keeps_todays_reading(self, question):
        """Narrowed: no connective inside, so the bracket is not structure."""
        decline = _decline(question)
        assert (decline.code, decline.reason) == ("", "unrecognised term '('")

    def test_an_exclusion_under_or_keeps_todays_mixed_decline(self):
        q = "How many households have YouTube above 0.8 or not news above 0.5 and sports above 0.5?"
        assert (_decline(q).code, _decline(q).reason) == ("", "the question mixes AND and OR; ask one at a time")

    def test_the_mixed_decline_stays_byte_identical(self):
        """A declined corpus question preserves its reason and adds no code to its trace."""
        q = "How many households have YouTube above 0.8 and sports above 0.5 or news above 0.5?"
        assert _decline(q).code == ""


class TestNamedDeclines:
    @pytest.mark.parametrize(
        "question",
        [
            "How many households have (YouTube above 0.8 and sports above 0.5 or news above 0.5)?",
            "How many households have (YouTube above 0.8 or) sports above 0.5?",
            "How many households have comedy (above 0.5 and YouTube above 0.8 or sports above 0.5)?",
            "How many households have (comedy above 0.5 and YouTube above 0.8 or) sports above 0.5?",
            "How many households have (YouTube above 0.8 or sports above 0.5 but not) news above 0.5?",
            "How many households have (sports above 0.5 or YouTube) above 0.8?",
            "How many households have (YouTube above 0.8 except news) above 0.5?",
            "How many households have (YouTube above 0.8 or sports above 0.5 ,) news above 0.5?",
        ],
        ids=[
            "mixed-inside",
            "one-condition-and-a-connective",
            "opens-inside-a-condition",
            "trailing-or",
            "trailing-not",
            "closes-inside-a-condition",
            "closes-inside-an-exclusion",
            "trailing-comma",
        ],
    )
    def test_a_bracket_that_is_not_a_group_declines_by_name(self, question):
        """Brackets that contain a connective must enclose two or more conditions joined by one connective."""
        decline = _decline(question)
        assert (decline.code, decline.reason) == (
            "bracket_not_a_group",
            "brackets must enclose two or more conditions joined by one connective",
        )

    def test_nested_brackets_decline_by_name(self):
        q = (
            "How many households have ((YouTube above 0.8 or sports above 0.5) and comedy above 0.5)"
            " and not news above 0.5?"
        )
        decline = _decline(q)
        assert (decline.code, decline.reason) == ("nesting_deeper_than_one_level", "nesting deeper than one level")

    @pytest.mark.parametrize("exclusion", ["except", "but not"])
    def test_the_bracketed_exclusion_clause_with_its_own_connective_declines(self, exclusion):
        """An exclusion after a bracket: the bracket around A or B does not say whether D is excluded."""
        q = (
            "How many households have (YouTube above 0.8 or sports above 0.5)"
            f" {exclusion} news above 0.5 and comedy above 0.5?"
        )
        assert _decline(q).code == "excluded_group_not_served"

    @pytest.mark.parametrize("connective", ["or", "and"])
    def test_an_exclusion_clause_with_its_own_connective_declines(self, connective):
        """ "A or B except C or D" and "A or B except C and D" are not served."""
        q = (
            "How many households have YouTube above 0.8 or sports above 0.5"
            f" except news above 0.5 {connective} comedy above 0.5?"
        )
        decline = _decline(q)
        assert (decline.code, decline.reason) == (
            "excluded_group_not_served",
            "an exclusion clause with its own connective is not served",
        )

    def test_an_exclusion_with_nothing_before_it_declines(self):
        """Never read as applying to what follows."""
        decline = _decline("How many households not news above 0.5, but YouTube above 0.8 or sports above 0.5?")
        assert (decline.code, decline.reason) == ("exclusion_without_base", "an exclusion needs a condition before it")

    def test_an_excluded_group_declines(self):
        """The question "not (A or B)" is not served."""
        decline = _decline("How many households have YouTube above 0.8 but not (news above 0.5 or comedy above 0.5)?")
        assert decline.code == "excluded_group_not_served"


class TestADeclineInsideAGroupedReadingIsFinal:
    """A grouped question with an unread clause declines; it is never read flat."""

    QUESTION = "How many households have YouTube above 0.8 or zzqx above 0.5 but not news above 0.5?"

    def test_the_unread_clause_declines_the_question(self):
        decline = _decline(self.QUESTION)
        assert decline.reason == "unrecognised term 'zzqx'"
        assert {s.name for s in decline.recognised} >= {"appAffinity", "genreAffinity"}

    def test_without_the_unread_clause_the_question_binds(self):
        """The control: the same shape with every clause read is answered."""
        q = "How many households have YouTube above 0.8 or sports above 0.5 but not news above 0.5?"
        assert _call(q) == Q2_WIRE


def _crafts_index() -> LabelIndex:
    rows = demo_rows(CATALOG.segments)
    genre = next(segment for segment in CATALOG.segments if segment.name == "genreAffinity")
    crafts = (f"{ID}genre/arts_crafts", "Arts (and Crafts)")
    return LabelIndex.from_rows(CATALOG.segments, {**rows, genre.name: [*rows[genre.name], crafts]})


CRAFTS_05 = _condition("genre", "arts_crafts", 0.5)


class TestAStoredLabelWinsOverStructure:
    def test_a_bracketed_label_reads_as_the_label(self):
        """When the whole bracketed text resolves as one stored label, it is the label, never a group."""
        result = bind("How many households have Arts (and Crafts) above 0.5?", CATALOG, _crafts_index())
        assert isinstance(result, BoundCall), result
        (entry,) = result.call["segments"]
        assert entry["params"]["genre"] == f"{ID}genre/arts_crafts" and "segmentGroups" not in result.call

    @pytest.mark.parametrize(
        "question",
        [
            "How many households have YouTube above 0.8 or Arts (and Crafts) above 0.5 but not news above 0.5?",
            "How many households have (YouTube above 0.8 or Arts (and Crafts) above 0.5) and not news above 0.5?",
        ],
        ids=["unbracketed", "inside-a-group"],
    )
    def test_the_label_wins_inside_a_grouped_question(self, question):
        """The label's bracket is neither a group nor a second level."""
        result = bind(question, CATALOG, _crafts_index())
        assert isinstance(result, BoundCall), result
        assert json.loads(json.dumps(result.call)) == {
            **Q2_WIRE,
            "segmentGroups": [{"logic": "OR", "segments": [YOUTUBE_08, CRAFTS_05]}],
        }
