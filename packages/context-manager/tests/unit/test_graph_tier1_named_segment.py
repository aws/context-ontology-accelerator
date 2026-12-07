# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A value two segments take binds to the one the question names; unnamed, it still declines as ambiguous (UAT T103).

Naming narrows only that choice: a value the named segment does not take still declines, and a segment the caller
may not evaluate names nothing.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from coa_serve.tier1.graph.binder import BoundCall, GraphDecline, bind
from coa_serve.tier1.graph.catalog import GraphCatalog
from coa_serve.tier1.graph.labels import LabelIndex

from .graph_tier1_fakes import ID
from .test_graph_tier1_binder import CATALOG, ROWS

pytestmark = pytest.mark.unit

_NAMED = "uat_g01_g02_20000101000000_graph_count"
_OTHER = "uat_secondary_live_graph_app_fans"
_BRANDS = "revenue_2024"  # takes brands only
_QUESTION = f"How many {_NAMED} for YouTube above 0.8?"


def _catalog(
    *, evaluable: frozenset[str] | None = None, without: str = "", brand_name: str = _BRANDS
) -> tuple[GraphCatalog, LabelIndex]:
    """The demo catalog with appAffinity saved twice under two synthetic names, and brandAffinity renamed."""
    app = next(s for s in CATALOG.segments if s.name == "appAffinity")
    brand = next(s for s in CATALOG.segments if s.name == "brandAffinity")
    rest = tuple(s for s in CATALOG.segments if s.name not in ("appAffinity", "brandAffinity"))
    added = (replace(app, name=_NAMED), replace(app, name=_OTHER), replace(brand, name=brand_name))
    segments = tuple(s for s in (*added, *rest) if s.name != without)
    rows = {**ROWS, _NAMED: ROWS["appAffinity"], _OTHER: ROWS["appAffinity"], brand_name: ROWS["brandAffinity"]}
    return replace(CATALOG, segments=segments, evaluable=evaluable), LabelIndex.from_rows(segments, rows)


def _bind(question: str, **kwargs) -> BoundCall | GraphDecline:
    return bind(question, *_catalog(**kwargs))


def test_the_named_segment_takes_the_value_both_segments_hold():
    result = _bind(_QUESTION)
    assert isinstance(result, BoundCall), result
    assert result.call["segments"] == [{"segment": _NAMED, "params": {"app": f"{ID}app/youtube", "minScore": 0.8}}]


def test_the_unnamed_value_still_fits_several_segments():
    result = _bind("How many households have YouTube above 0.8?")
    assert isinstance(result, GraphDecline), result
    assert result.reason == f"'youtube' > fits several segments: {_NAMED}, {_OTHER}"


def test_a_hidden_named_segment_names_nothing():
    visible = frozenset(s.name for s in _catalog()[0].segments) - {_NAMED}
    hidden = _bind(_QUESTION, evaluable=visible)
    missing = _bind(_QUESTION, without=_NAMED)
    assert isinstance(hidden, GraphDecline), hidden
    assert isinstance(missing, GraphDecline), missing
    assert (hidden.reason, hidden.recognised) == (missing.reason, missing.recognised)


@pytest.mark.parametrize("without", ["", _OTHER], ids=["several_candidates", "one_candidate"])
def test_an_incompatible_named_segment_declines(without):
    result = _bind(f"How many {_BRANDS} for YouTube above 0.8?", without=without)
    assert isinstance(result, GraphDecline), result
    assert result.reason == "no named segment takes 'youtube'"


@pytest.mark.parametrize("join", ["and", "or"])
def test_each_explicit_name_selects_its_own_condition(join):
    result = _bind(f"How many {_NAMED} for YouTube above 0.8 {join} {_OTHER} for YouTube above 0.5?")
    assert isinstance(result, BoundCall), result
    assert [s["segment"] for s in result.call["segments"]] == [_NAMED, _OTHER]


def test_one_conditions_name_does_not_resolve_an_ambiguous_neighbour():
    result = _bind(f"How many {_NAMED} for YouTube above 0.8 and YouTube above 0.5?")
    assert isinstance(result, GraphDecline), result


def test_a_stored_value_is_not_an_explicit_segment_name():
    result = _bind("How many YouTube above 0.8?", brand_name="youtube", without=_OTHER)
    assert isinstance(result, BoundCall), result
    assert result.call["segments"][0]["segment"] == _NAMED


def test_a_shorter_segment_name_inside_an_incompatible_name_is_not_a_fallback():
    name = f"{_NAMED}_only"
    result = _bind(f"How many {name} for YouTube above 0.8?", brand_name=name)
    assert isinstance(result, GraphDecline), result


def test_two_conditions_still_bind_their_own_segments():
    result = _bind(f"How many {_NAMED} for YouTube above 0.8 and ChatGPT ad above 0.5?")
    assert isinstance(result, BoundCall), result
    assert [s["segment"] for s in result.call["segments"]] == [_NAMED, _BRANDS]


@pytest.mark.parametrize("join", ["and", "or"])
def test_connector_in_segment_name_cannot_select_a_different_segment(join):
    name = f"revenue_{join}_sales"
    result = _bind(f"How many {name} for YouTube above 0.8?", brand_name=name, without=_OTHER)
    assert isinstance(result, GraphDecline), result
    assert result.reason == "no named segment takes 'youtube'"


def test_internal_or_preserves_an_ordinary_and_between_conditions():
    name = "revenue_or_sales"
    result = _bind(f"How many {name} for ChatGPT ad above 0.8 and {_NAMED} for YouTube above 0.5?", brand_name=name)
    assert isinstance(result, BoundCall), result
    assert [s["segment"] for s in result.call["segments"]] == [name, _NAMED]
    assert result.call.get("segmentLogic", "AND") == "AND"


def test_a_stored_label_matching_a_name_with_a_connector_remains_a_value():
    name = "revenue_and_sales"
    catalog, _ = _catalog(brand_name=name, without=_OTHER)
    rows = {_NAMED: [(f"{ID}app/youtube", "Revenue and Sales")]}
    result = bind("How many Revenue and Sales above 0.8?", catalog, LabelIndex.from_rows(catalog.segments, rows))
    assert isinstance(result, BoundCall), result
    assert result.call["segments"] == [{"segment": _NAMED, "params": {"app": f"{ID}app/youtube", "minScore": 0.8}}]
