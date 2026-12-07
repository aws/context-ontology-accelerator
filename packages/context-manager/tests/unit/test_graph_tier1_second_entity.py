# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 with a second entity: a segment over another entity must not make every question decline.

The fixture is the demo catalog plus an entity named ``affinity`` and a segment over it, as the live demo namespace has.
"affinity" is also a word of the household segments' names ("app affinity"): read inside a condition it is that
segment's word, and only elsewhere is it the other entity.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.graph.binder import BoundCall, GraphDecline, bind
from coa_serve.tier1.graph.catalog import parse_catalog
from coa_serve.tier1.graph.labels import LabelIndex

from .graph_tier1_fakes import CATALOG_BODY, SAMPLES, demo_rows, load

pytestmark = pytest.mark.unit

ONE_ENTITY = parse_catalog(CATALOG_BODY)
TWO_ENTITIES = parse_catalog(load("affinity_two_entity_catalog.json"))
INDEX = LabelIndex.from_rows(ONE_ENTITY.segments, demo_rows(ONE_ENTITY.segments))
ANSWERABLE = SAMPLES[:6]


def test_the_fixture_lists_both_entities():
    assert [e.name for e in TWO_ENTITIES.entities] == ["household", "affinity"]


@pytest.mark.parametrize("sample", ANSWERABLE, ids=[s["label"] for s in ANSWERABLE])
def test_a_sample_question_binds_to_the_same_call_as_with_one_entity(sample):
    one, two = bind(sample["question"], ONE_ENTITY, INDEX), bind(sample["question"], TWO_ENTITIES, INDEX)
    assert isinstance(one, BoundCall), one
    assert isinstance(two, BoundCall), two
    assert two.call == one.call == sample["request"]


@pytest.mark.parametrize(
    "question",
    [
        "How many affinity have a YouTube app affinity above 0.8?",
        "How many households and affinity have a YouTube app affinity above 0.8?",
    ],
)
def test_the_other_entity_named_outside_a_condition_still_declines(question):
    result = bind(question, TWO_ENTITIES, INDEX)
    assert isinstance(result, GraphDecline), result
    assert result.reason.startswith("the question asks about affinity")
    assert result.reason.endswith("; the segments select household")


SUBJECT_IS_THE_OTHER_ENTITY = [
    "How many YouTube affinity are above 0.8?",
    "How many YouTube app affinity are above 0.8?",
    "How many YouTube affinity have a score above 0.8?",
    "Count YouTube affinity above 0.8",
    "Which YouTube affinity are above 0.8?",
    "How many of the YouTube affinity are above 0.8?",
]


@pytest.mark.parametrize("question", SUBJECT_IS_THE_OTHER_ENTITY)
def test_the_other_entity_as_the_questions_subject_declines(question):
    result = bind(question, TWO_ENTITIES, INDEX)
    assert isinstance(result, GraphDecline), result
    assert result.reason == "the question asks about affinity; the segments select household"


def test_a_condition_after_the_verb_keeps_the_segments_reading():
    question = "How many have a YouTube app affinity above 0.8?"
    one, two = bind(question, ONE_ENTITY, INDEX), bind(question, TWO_ENTITIES, INDEX)
    assert isinstance(two, BoundCall), two
    assert isinstance(one, BoundCall) and two.call == one.call


def test_an_entity_word_that_is_no_segment_word_names_its_entity_even_inside_a_condition():
    body = load("affinity_two_entity_catalog.json")
    body["entities"].append({"entityId": "device", "name": "device", "dimensions": []})
    result = bind("How many households have a YouTube device above 0.8?", parse_catalog(body), INDEX)
    assert isinstance(result, GraphDecline), result
    assert result.reason == "the question asks about device, household; the segments select household"
