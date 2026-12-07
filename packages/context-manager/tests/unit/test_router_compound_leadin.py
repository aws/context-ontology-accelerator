# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix C: a compound question is recognised by its enumeration, not its lead-in.

``parse_verdict`` forces an ``independent`` relation (which ``decide`` routes to a
compound plan) when the question explicitly enumerates two or more parts, whatever
words introduce them, so "Answer both parts." and "Two parts. ..." no longer fall
to a single answer or a task plan the way the lead-in words alone made the model do.
"""

from __future__ import annotations

import json

import pytest
from coa_serve.router import (
    ConceptMatches,
    DocumentMatches,
    PlanKind,
    Relation,
    Tier,
    decide,
    parse_verdict,
)

pytestmark = pytest.mark.unit

_TWO_PARTS = {
    "tiers": ["knowledge", "structured"],
    "operation": "lookup",
    "parts": [
        {"text": "how long between the last transmission and the explosion report", "tiers": ["knowledge"]},
        {"text": "what gross margin did the company report in its latest filing", "tiers": ["structured"]},
    ],
    # The model mislabels the relation: the deterministic rule must override it.
    "relation": "combine",
}


def _verdict(relation: str, query: str):
    data = dict(_TWO_PARTS, relation=relation)
    return parse_verdict(json.dumps(data), query=query)


@pytest.mark.parametrize(
    "query",
    [
        "(1) how long between transmissions? (2) what gross margin in the latest filing?",
        "Part 1: the elapsed time. Part 2: the latest gross margin.",
        "Two parts. First the elapsed time, then the latest gross margin.",
        "Answer both parts: the elapsed time and the latest gross margin.",
    ],
)
def test_enumerated_compound_forces_independent_regardless_of_leadin(query):
    intent = _verdict("combine", query)
    assert intent.flags.relation is Relation.INDEPENDENT


def test_a_dependent_enumerated_question_keeps_its_dependency():
    intent = _verdict("dependent", "Part 1: the elapsed time. Part 2: the latest gross margin.")
    assert intent.flags.relation is Relation.DEPENDENT


def test_a_multi_step_enumerated_question_stays_a_task_plan():
    data = dict(_TWO_PARTS, relation="dependent", operation="multi_step")
    data["parts"] = [
        {"text": "Which region had the lowest Q3 revenue?", "tiers": ["structured"]},
        {"text": "What was its headcount?", "tiers": ["structured"]},
    ]
    query = "Part 1: Which region had the lowest Q3 revenue? Part 2: What was its headcount?"
    intent = parse_verdict(json.dumps(data), query=query)
    assert intent.flags.relation is Relation.DEPENDENT
    decision = decide(ConceptMatches(), DocumentMatches(), intent, (Tier.STRUCTURED, Tier.KNOWLEDGE))
    assert decision.kind is PlanKind.TASK


def test_compound_verdict_routes_to_compound_plan():
    intent = _verdict("combine", "Part 1: the elapsed time. Part 2: the latest gross margin.")
    decision = decide(ConceptMatches(), DocumentMatches(), intent, (Tier.STRUCTURED, Tier.KNOWLEDGE))
    assert decision.kind is PlanKind.COMPOUND


def test_single_marker_without_multiplicity_is_left_alone():
    # One bare "(1)" in an ordinary two-part relation stays as the model labelled it.
    intent = _verdict("combine", "What was cause (1) of the accident and its probable factor?")
    assert intent.flags.relation is Relation.COMBINE


def test_a_genuine_backreference_stays_dependent_not_compound():
    data = dict(
        _TWO_PARTS,
        relation="combine",
        parts=[
            {"text": "which driver won the most races", "tiers": ["structured"]},
            {"text": "what is that driver's nationality", "tiers": ["structured"]},
        ],
    )
    intent = parse_verdict(json.dumps(data), query="Part 1: the top driver. Part 2: that driver's nationality.")
    # The back-reference rule wins: a dependent chain, not a compound question.
    assert intent.flags.relation is Relation.DEPENDENT


def test_no_markers_leaves_relation_unchanged():
    intent = _verdict("combine", "How do the company's revenue and cost of sales compare this quarter?")
    assert intent.flags.relation is Relation.COMBINE
