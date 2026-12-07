# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 reads 'fans of X', a value with no comparison, as X's threshold segment at its default.

The same as SQL, whose fragment takes minScore's default 0.5 with a strict '>': "Streamflix and sports" is 8 on
both (the cross-check). The segment chosen is the value's strict '>' segment with a default
threshold. A plain 'A or B' keeps today's decline, and so does any question with 'or'. 'any' wording
keeps today's reading, and a question without a count or members intent keeps its "no threshold" decline. Every
count here is also recounted from the demo's data.json.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from coa_serve.tier1.graph.binder import BoundCall, GraphDecline, bind
from coa_serve.tier1.graph.catalog import parse_catalog
from coa_serve.tier1.graph.labels import LabelIndex

from .graph_tier1_fakes import CATALOG_BODY, ID, demo_rows

pytestmark = pytest.mark.unit

CATALOG = parse_catalog(CATALOG_BODY)
INDEX = LabelIndex.from_rows(CATALOG.segments, demo_rows(CATALOG.segments))
DATA_PATH = Path(__file__).resolve().parents[3] / "metric-graph" / "tests" / "fixtures" / "affinity" / "data.json"
if not DATA_PATH.exists():
    pytest.skip(f"{DATA_PATH} is not in the public mirror", allow_module_level=True)
DATA = json.loads(DATA_PATH.read_text())


def _at_default(kind: str, target: str, **extra) -> dict:
    return {"segment": f"{kind}Affinity", "params": {kind: f"{ID}{kind}/{target}", "minScore": 0.5}, **extra}


def _above(item: dict, kind: str, target: str) -> bool:
    score = item["scores"].get(kind, {}).get(target)
    return score is not None and Decimal(score) > Decimal("0.5")


def _count(*conditions: tuple[str, str, bool]) -> int:
    """Households meeting every (kind, target, included) at the default > 0.5, from data.json."""
    return sum(1 for item in DATA.values() if all(_above(item, k, t) == keep for k, t, keep in conditions))


def _call(question: str) -> dict:
    result = bind(question, CATALOG, INDEX)
    assert isinstance(result, BoundCall), result
    return json.loads(json.dumps(result.call))


def _reason(question: str) -> str:
    result = bind(question, CATALOG, INDEX)
    assert isinstance(result, GraphDecline), result
    return result.reason


COUNT = {"entity": "household", "metrics": ["member_count"]}
PROTOTYPE = DATA_PATH.parent / "prototype"


def _engine_count(call: dict) -> int:
    """The call's count on the demo graph, through the real graph engine (a graph call names no entity)."""
    measure_runtime = pytest.importorskip("coa_metric_graph.measure_runtime")
    files = (PROTOTYPE / name for name in ("segments.yaml", "sources.json", "measures.json"))
    result = measure_runtime.execute_measure(*files, {k: v for k, v in call.items() if k != "entity"})
    assert result["status"] == "ok", result
    return result["value"]


class TestAValueWithNoComparisonTakesTheDefault:
    @pytest.mark.parametrize(
        ("question", "segments", "expected"),
        [
            (
                "How many households have Streamflix and sports?",
                [_at_default("app", "streamflix"), _at_default("genre", "sports")],
                _count(("app", "streamflix", True), ("genre", "sports", True)),
            ),
            (
                "How many households are fans of Streamflix?",
                [_at_default("app", "streamflix")],
                _count(("app", "streamflix", True)),
            ),
            (
                "How many households are Streamflix fans and sports fans?",
                [_at_default("app", "streamflix"), _at_default("genre", "sports")],
                _count(("app", "streamflix", True), ("genre", "sports", True)),
            ),
            (  # from the phrasing set: a decline before, a count now (DECIDED in the allow-rule test)
                "How many households have YouTube?",
                [_at_default("app", "youtube")],
                _count(("app", "youtube", True)),
            ),
            (
                "How many households have Streamflix but not sports?",
                [_at_default("app", "streamflix"), _at_default("genre", "sports", polarity="exclude")],
                _count(("app", "streamflix", True), ("genre", "sports", False)),
            ),
        ],
        ids=["streamflix-and-sports", "fans-of", "fans", "youtube", "but-not"],
    )
    def test_the_call_is_the_threshold_segment_at_its_default(self, question, segments, expected):
        call = _call(question)
        assert call == {**COUNT, "segments": segments}
        assert _engine_count(call) == expected  # the changed answer, checked against data.json

    def test_streamflix_and_sports_is_8_as_on_sql(self):
        assert _count(("app", "streamflix", True), ("genre", "sports", True)) == 8

    def test_a_written_threshold_still_wins(self):
        assert _call("How many households have Streamflix above 0.8?")["segments"] == [
            {"segment": "appAffinity", "params": {"app": f"{ID}app/streamflix", "minScore": 0.8}}
        ]


class TestTodaysDeclinesStay:
    @pytest.mark.parametrize(
        ("question", "reason"),
        [
            ("How many households have Streamflix or sports?", "no threshold for 'streamflix'"),
            ("How many households are fans of Streamflix or sports?", "no threshold for 'streamflix'"),
            ("How many households have YouTube above 0.8 or sports?", "no threshold for 'sports'"),
            ("How many households have any Streamflix affinity?", "unrecognised term 'any'"),
            # from the phrasing set; it stays declined
            ("What is the min YouTube app affinity score?", "no threshold for 'youtube'"),
        ],
        ids=["plain-a-or-b", "fans-a-or-b", "or-with-one-bare", "any-wording", "no-intent"],
    )
    def test_the_decline_is_unchanged(self, question, reason):
        assert _reason(question) == reason
