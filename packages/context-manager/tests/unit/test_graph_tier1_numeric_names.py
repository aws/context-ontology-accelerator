# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A number inside a segment's name (``revenue_2024``) is read as a name word where the whole name is written.

Anywhere else it is still a threshold without a comparison, and declines.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from coa_serve.tier1.graph.binder import BoundCall, GraphDecline, bind
from coa_serve.tier1.graph.catalog import GraphCatalog, GraphSegment
from coa_serve.tier1.graph.labels import LabelIndex

from .graph_tier1_fakes import ID
from .test_graph_tier1_binder import CATALOG, ROWS

pytestmark = pytest.mark.unit

_UAT_NAME = "uat_g67_g31_20261117174924_graph_count"


def _unbounded(segment: GraphSegment, name: str) -> GraphSegment:
    return replace(segment, name=name, threshold_parameter=replace(segment.threshold_parameter, maximum=None))


def _renamed(name: str, *, evaluable: frozenset[str] | None = None) -> tuple[GraphCatalog, LabelIndex]:
    segments = tuple(_unbounded(s, name) if s.name == "appAffinity" else s for s in CATALOG.segments)
    rows = {name if key == "appAffinity" else key: value for key, value in ROWS.items()}
    return replace(CATALOG, segments=segments, evaluable=evaluable), LabelIndex.from_rows(segments, rows)


def _bind(question: str, name: str, **kwargs) -> BoundCall | GraphDecline:
    catalog, index = _renamed(name, **kwargs)
    return bind(question, catalog, index)


def _youtube(segment: str, score: float) -> dict:
    return {"segment": segment, "params": {"app": f"{ID}app/youtube", "minScore": score}}


@pytest.mark.parametrize(
    ("question", "name", "score"),
    [
        pytest.param("How many households have revenue_2024 for YouTube?", "revenue_2024", 0.5, id="exact_name"),
        pytest.param(f"How many households have {_UAT_NAME} for YouTube?", _UAT_NAME, 0.5, id="exact_uat_name"),
        # the UAT's own question: its 'for' is filler, as 'with' is
        pytest.param(f"How many {_UAT_NAME} for YouTube above 0.8?", _UAT_NAME, 0.8, id="uat_name_and_threshold"),
        pytest.param(
            "How many households have revenue_2024 YouTube above 10?", "revenue_2024", 10.0, id="name_and_threshold"
        ),
    ],
)
def test_a_name_with_a_number_binds(question, name, score):
    result = _bind(question, name)
    assert isinstance(result, BoundCall), result
    assert result.call["segments"] == [_youtube(name, score)]


@pytest.mark.parametrize(
    "question",
    [
        "How many households 5",
        "How many households have YouTube above 0.8 2024?",
        "How many households have 2024 YouTube above 0.8?",
        "How many households have revenue_2025 YouTube above 0.8?",
    ],
)
def test_a_stray_number_still_declines(question):
    result = _bind(question, "revenue_2024")
    assert isinstance(result, GraphDecline), result
    assert "without a comparison" in result.reason


def test_a_hidden_segments_number_is_not_a_name_word():
    # a segment the caller may not evaluate lends no words: its name declines as a name nobody saved does
    visible = frozenset(s.name for s in CATALOG.segments) - {"appAffinity"}
    question = "How many households have revenue_2024 YouTube above 0.8?"
    hidden = _bind(question, "revenue_2024", evaluable=visible)
    missing = _bind(question, "unrelated", evaluable=visible)
    assert isinstance(hidden, GraphDecline), hidden
    assert isinstance(missing, GraphDecline), missing
    assert (hidden.reason, hidden.recognised) == (missing.reason, missing.recognised)
