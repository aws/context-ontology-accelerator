# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 answers average / highest / lowest score questions from saved metrics.

The contract with metric-service is tests/unit/fixtures/t1a-catalog-and-calls.json: the GetEvaluateCatalog body it
serves for the graph aggregate metrics, and per question the call the real serve client must POST (metric-service's own
test
proves each call's value). The route runs end to end through the real EvaluateMetricsClient and catalog reader over
a mock transport. A catalog whose metrics declare no filterFields behaves exactly as before.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from .graph_tier1_fakes import CATALOG_BODY, SAMPLES, Route
from .test_graph_tier1_route import _answers, _Harness, _result

pytestmark = pytest.mark.unit

CONTRACT = json.loads(
    (Path(__file__).resolve().parents[4] / "tests" / "unit" / "fixtures" / "t1a-catalog-and-calls.json").read_text()
)
QUESTIONS = CONTRACT["questions"]
MEMBER_QUESTIONS = (  # each asks for households, not a value
    "What are the top YouTube households?",
    "Who are the top YouTube households?",
    "What are the top YouTube TV households?",
    "Who has the highest YouTube app affinity?",
    "Who has the highest YouTube app affinity score?",
    "Who are the average YouTube households?",
    "What are average YouTube households?",
)
TIER2_QUESTIONS = (
    "How many households are in the Metro West DMA?",
    "How many households are in the Hill Country DMA?",
)


def _harness(catalog: object) -> _Harness:
    return _Harness(Route(catalog=catalog, answers=_answers()))


@pytest.mark.parametrize("item", QUESTIONS, ids=[q["question"] for q in QUESTIONS])
async def test_each_question_posts_the_contract_call_and_is_answered_in_tier1(item: dict) -> None:
    h = _harness(CONTRACT["catalog"])
    outcome = await h.resolve(item["question"])
    assert h.route.posted() == [item["call"]]
    assert outcome.response is not None and outcome.response.result.tier == 1
    step = h.step()
    assert (step.status, step.detail["call"]) == ("success", item["call"])  # "Why?": the metric and its target


@pytest.mark.parametrize("item", QUESTIONS, ids=[q["question"] for q in QUESTIONS])
async def test_the_answer_shows_the_served_value_and_a_flat_table(item: dict) -> None:
    """The route's real body: the value, with AVG at 4 places and a true 0.00, is the answer; no cell is a dict."""
    answers = {json.dumps(item["call"], sort_keys=True): (200, item["body"])}
    h = _Harness(Route(catalog=CONTRACT["catalog"], answers=answers))
    result = _result(await h.resolve(item["question"]))
    (metric,) = item["call"]["metrics"]
    assert result["synthesizedAnswer"] == f"{metric}: {item['value']}"
    (row,) = result["resultRows"]
    assert not any(isinstance(v, dict) for v in row.values()), row
    assert item["value"] in [str(v) for v in row.values()]


async def test_minimum_picks_min_and_does_not_collide_with_min_score() -> None:
    h = _harness(CONTRACT["catalog"])
    await h.resolve("What is the minimum CityCars brand affinity score of any household?")
    (posted,) = h.route.posted()
    assert posted["metrics"] == ["brand_affinity_score_min"]


@pytest.mark.parametrize("item", QUESTIONS, ids=[q["question"] for q in QUESTIONS])
async def test_a_catalog_without_filter_fields_declines_them_as_today(item: dict) -> None:
    h = _harness(CATALOG_BODY)
    outcome = await h.resolve(item["question"])
    assert h.route.posted() == []
    assert h.step().status == "declined" and outcome.response is None


@pytest.mark.parametrize("sample", SAMPLES, ids=[s["question"] for s in SAMPLES])
async def test_the_s4_samples_give_the_same_calls_with_the_graph_aggregate_metrics_present(sample: dict) -> None:
    before, after = _harness(CATALOG_BODY), _harness(CONTRACT["catalog"])
    await before.resolve(sample["question"])
    await after.resolve(sample["question"])
    assert after.route.posted() == before.route.posted()
    assert after.step().status == before.step().status


@pytest.mark.parametrize("question", TIER2_QUESTIONS)
async def test_a_dma_question_still_declines_with_nothing_recognised(question: str) -> None:
    h = _harness(CONTRACT["catalog"])
    outcome = await h.resolve(question)
    assert h.route.posted() == []
    step = h.step()
    assert (step.status, step.detail["recognised"]) == ("declined", [])
    assert outcome.declined is None  # nothing forwarded: Tier 2 answers it with the fallback line, unchanged


@pytest.mark.parametrize("question", MEMBER_QUESTIONS)
async def test_a_question_asking_for_households_gets_no_score(question: str) -> None:
    """'who', or no measure named ('top YouTube households'), is not an aggregate question; nothing is posted."""
    h = _harness(CONTRACT["catalog"])
    outcome = await h.resolve(question)
    assert h.route.posted() == []
    assert h.step().status == "declined" and outcome.response is None


def _only_other_measure(catalog: dict) -> dict:
    """The catalog with its one AVG App metric measuring watch minutes instead of the score."""
    other = copy.deepcopy(catalog)
    (metric,) = [m for m in other["metrics"] if m["name"] == "app_affinity_score_avg"]
    metric["name"] = "app_watch_minutes_avg"
    metric["measure"]["field"] = "app_affinity_records.watch_minutes"
    return other


async def test_the_metric_is_chosen_by_the_measure_the_question_names() -> None:
    """With no AVG App metric of the score, the score question declines; it never answers watch minutes."""
    h = _harness(_only_other_measure(CONTRACT["catalog"]))
    outcome = await h.resolve("What is the average YouTube app affinity score?")
    assert h.route.posted() == []
    assert h.step().status == "declined" and outcome.response is None


async def test_a_metric_of_another_entity_is_not_chosen() -> None:
    """The metric must aggregate over the question's entity (metricFilterFields' entityId)."""
    other = copy.deepcopy(CONTRACT["catalog"])
    for entry in other["metricFilterFields"]:
        entry["entityId"] = "01JOTHERENTITY000000000000"
    h = _harness(other)
    outcome = await h.resolve("What is the average YouTube app affinity score?")
    assert h.route.posted() == []
    assert h.step().status == "declined" and outcome.response is None
