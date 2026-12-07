# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 binder: a typed question to exactly one EvaluateMetrics call, or an honest decline.

The acceptance oracle: typed, the six answerable Playground questions bind to exactly the calls the structured
samples send (structured-samples.ts:59-118), and the seventh ("nine YouTube conditions at once") declines.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from coa_serve.tier1.graph.binder import BoundCall, GraphDecline, bind
from coa_serve.tier1.graph.catalog import parse_catalog
from coa_serve.tier1.graph.labels import LabelIndex

from .graph_tier1_fakes import CATALOG_BODY, ID, SAMPLES, demo_rows

pytestmark = pytest.mark.unit

CATALOG = parse_catalog(CATALOG_BODY)
ROWS = demo_rows(CATALOG.segments)
INDEX = LabelIndex.from_rows(CATALOG.segments, ROWS)
ANSWERABLE = SAMPLES[:6]
SINGLE = SAMPLES[0]["request"]
SAMPLES_TS = Path(__file__).parents[4] / "packages/web-app/src/components/Chat/SamplePrompts/structured-samples.ts"


def _wire(call: dict) -> dict:
    return json.loads(json.dumps(call))


def _bound(question: str, index: LabelIndex = INDEX) -> BoundCall:
    result = bind(question, CATALOG, index)
    assert isinstance(result, BoundCall), result
    return result


def _declined(question: str, index: LabelIndex = INDEX) -> GraphDecline:
    result = bind(question, CATALOG, index)
    assert isinstance(result, GraphDecline), result
    return result


def _condition(kind: str, target: str, score: float, **extra) -> dict:
    return {"segment": f"{kind}Affinity", "params": {kind: f"{ID}{kind}/{target}", "minScore": score}, **extra}


class TestGoldenCalls:
    @pytest.mark.parametrize("sample", ANSWERABLE, ids=[s["label"] for s in ANSWERABLE])
    def test_the_typed_sample_question_binds_to_the_samples_exact_call(self, sample):
        assert _wire(_bound(sample["question"]).call) == sample["request"]

    @pytest.mark.parametrize("sample", ANSWERABLE, ids=[s["label"] for s in ANSWERABLE])
    def test_thresholds_keep_the_samples_json_number_type(self, sample):
        call = _bound(sample["question"]).call
        assert all(type(s["params"]["minScore"]) is float for s in call["segments"])

    def test_the_nine_conditions_sample_declines_honestly(self):
        typed_refusal = SAMPLES[6]
        assert typed_refusal["label"] == "Typed refusal"
        decline = _declined(typed_refusal["question"])
        assert "match" in decline.reason
        assert "appAffinity" in [s.name for s in decline.recognised]

    @pytest.mark.skipif(not SAMPLES_TS.exists(), reason="the web app is not in this checkout")
    def test_the_fixture_questions_are_the_web_apps_sample_questions(self):
        text = SAMPLES_TS.read_text()
        for sample in SAMPLES:
            assert json.dumps(sample["question"]) in text or sample["question"] in text, sample["label"]

    def test_the_bound_spans_name_each_value(self):
        assert _bound(SAMPLES[1]["question"]).spans == ("youtube", "chatgpt ad", "youtube tv")


class TestParaphrases:
    @pytest.mark.parametrize(
        "question",
        [
            "Count households whose YouTube app affinity score is greater than 0.8",
            "households with youtube over 0.8, how many",
            "How many households have a YouTube affinity more than 0.8?",
        ],
    )
    def test_a_paraphrase_binds_to_the_same_call(self, question):
        assert _wire(_bound(question).call) == SINGLE

    def test_at_least_binds_the_segment_that_declares_at_least(self):
        call = _bound("How many households have YouTube at least 0.8?").call
        assert call["segments"] == [
            {"segment": "appAffinityAtLeast", "params": {"app": ID + "app/youtube", "minScore": 0.8}}
        ]

    def test_which_households_is_a_members_read(self):
        call = _bound("Which households have YouTube above 0.8?").call
        assert _wire(call) == {
            "entity": "household",
            "segments": SINGLE["segments"],
            "read": "members",
            "maxMembers": 100,
        }

    def test_a_members_question_asks_for_a_bounded_member_list(self):
        """A members read without maxMembers is always refused by the route's shape check."""
        call = _wire(_bound("Which households have a YouTube app affinity above 0.8?").call)
        assert call == {
            "entity": "household",
            "segments": [_condition("app", "youtube", 0.8)],
            "read": "members",
            "maxMembers": 100,
        }

    def test_a_leading_decimal_threshold_keeps_its_point(self):
        """'above .8' is 0.8, not 8."""
        assert _wire(_bound("How many households have a YouTube app affinity above .8?").call) == SINGLE

    def test_a_repeated_dimension_declines(self):
        """groupBy [dma, dma] is a call the route refuses."""
        _declined("By DMA, by DMA, how many households have YouTube above 0.5?")

    def test_nine_typed_conditions_bind_and_are_left_to_the_routes_typed_refusal(self):
        question = "How many households have " + " and ".join(f"YouTube above 0.{n}" for n in range(1, 10)) + "?"
        call = _bound(question).call
        assert len(call["segments"]) == 9

    def test_a_graph_label_binds_like_the_local_name(self):
        index = LabelIndex.from_rows(CATALOG.segments, {"appAffinity": [(ID + "app/yt", "YouTube")]})
        call = _bound("How many households have YouTube above 0.8?", index).call
        assert call["segments"][0]["params"]["app"] == ID + "app/yt"


class TestDeclines:
    def test_an_unknown_value_declines_with_the_segments_its_class_word_names(self):
        decline = _declined("How many households have a TikTok app affinity above 0.8?")
        assert "tiktok" in decline.reason
        assert {s.name for s in decline.recognised} == {"appAffinity", "appAffinityAtLeast"}

    def test_a_value_two_classes_claim_declines_without_a_class_word(self):
        rows = {**ROWS, "networkAffinity": [*ROWS["networkAffinity"], (ID + "network/sports", None)]}
        index = LabelIndex.from_rows(CATALOG.segments, rows)
        decline = _declined("How many households have sports above 0.5?", index)
        assert "ambiguous" in decline.reason
        assert {s.name for s in decline.recognised} == {"genreAffinity", "networkAffinity"}
        call = _bound("How many households have a sports genre affinity above 0.5?", index).call
        assert call["segments"] == [_condition("genre", "sports", 0.5)]

    def test_a_comparison_the_segment_does_not_declare_declines(self):
        decline = _declined("How many households have a ChatGPT ad affinity at least 0.5?")
        assert "'>='" in decline.reason and "brandAffinity" in decline.reason
        assert [s.name for s in decline.recognised] == ["brandAffinity"]

    @pytest.mark.parametrize("threshold", ["1.5", "-0.2", "80"])
    def test_a_threshold_outside_the_declared_bounds_declines(self, threshold):
        decline = _declined(f"How many households have YouTube above {threshold}?")
        assert "outside" in decline.reason and threshold in decline.reason

    def test_mixed_and_or_declines(self):
        decline = _declined(
            "How many households have YouTube above 0.8 and YouTube TV above 0.8 or a sports genre affinity above 0.9?"
        )
        assert "AND and OR" in decline.reason

    @pytest.mark.parametrize(
        "question",
        ["How many households without YouTube above 0.8?", "How many households have not YouTube above 0.8?"],
    )
    def test_an_exclusion_without_an_included_segment_declines(self, question):
        assert "exclusion" in _declined(question).reason

    @pytest.mark.parametrize(
        ("expected_text", "expected"),
        [
            pytest.param(
                "exclusion",
                "How many households have YouTube above 0.8 or not YouTube TV above 0.8?",
                id="an_exclusion_under_or_declines",
            ),
            # A bare value takes its segment's default (test_graph_tier1_bare_value_default), except with 'or'.
            pytest.param(
                "threshold",
                "How many households have YouTube or sports?",
                id="a_value_without_a_threshold_declines_under_or",
            ),
            pytest.param(
                "0.8", "How many households have YouTube 0.8?", id="a_threshold_without_a_comparison_declines"
            ),
            pytest.param(
                "intent",
                "Households with YouTube above 0.8",
                id="a_question_without_a_count_or_members_intent_declines",
            ),
        ],
    )
    def test_an_exclusion_under_or_declines_cases(self, expected_text, expected):
        assert expected_text in _declined(expected).reason

    def test_an_unknown_dimension_declines(self):
        decline = _declined("By region, how many households have YouTube above 0.8?")
        assert "region" in decline.reason
        assert "appAffinity" in [s.name for s in decline.recognised]

    @pytest.mark.parametrize(
        "question", ["How many households have YouTube above 0.8%?", "How many households (YouTube above 0.8)?"]
    )
    def test_an_unread_symbol_declines(self, question):
        assert _declined(question).reason

    def test_a_question_naming_no_graph_value_recognises_nothing(self):
        decline = _declined("What is the capital of France?")
        assert decline.recognised == ()

    @pytest.mark.parametrize(
        "question",
        [
            "What was total revenue from YouTube subscriptions last quarter?",
            "How many orders came from YouTube last month?",
        ],
    )
    def test_a_graph_value_among_words_the_graph_does_not_know_recognises_nothing(self, question):
        decline = _declined(question)
        assert decline.reason.startswith("unrecognised term")
        assert decline.recognised == ()

    def test_a_catalog_without_graph_segments_recognises_nothing(self):
        body = copy.deepcopy(CATALOG_BODY)
        body["segments"] = []
        result = bind(SAMPLES[0]["question"], parse_catalog(body), INDEX)
        assert isinstance(result, GraphDecline) and result.recognised == ()


class TestDeterminism:
    @pytest.mark.parametrize("sample", SAMPLES, ids=[s["label"] for s in SAMPLES])
    def test_the_same_question_gives_the_same_result_a_hundred_times(self, sample):
        first = bind(sample["question"], CATALOG, INDEX)
        assert all(bind(sample["question"], CATALOG, INDEX) == first for _ in range(100))
