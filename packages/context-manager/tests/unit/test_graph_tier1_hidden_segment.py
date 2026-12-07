# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 answers a caller about a segment outside their grant exactly as about a segment that is absent.

A grant that names only the metric app_affinity_score_avg keeps the segment that metric filters on readable as part
of it (for its values and its entity), but the names of the others are not the caller's to probe: a question that
spells out a hidden segment's name must decline with the same reason as when that segment does not exist.
"""

from __future__ import annotations

import copy
from dataclasses import replace

import pytest
from coa_serve.tier1.graph.binder import BoundCall, GraphDecline, bind
from coa_serve.tier1.graph.catalog import GraphCatalog, GraphMetric, parse_catalog
from coa_serve.tier1.graph.labels import LabelIndex
from coa_serve.tier1.graph.route import readable_catalog

from .graph_tier1_fakes import CATALOG_BODY, demo_rows

pytestmark = pytest.mark.unit

_BASE = parse_catalog(CATALOG_BODY)
_APP = next(s for s in _BASE.segments if s.name == "appAffinity")
_HIDDEN = replace(_APP, segment_id="seg-hidden", name="appChurnedHidden")
_HOUSEHOLD = next(e for e in _BASE.entities if e.name == _APP.entity)
_METRIC = GraphMetric(
    "metric-1",
    "app_affinity_score_avg",
    "AVG",
    "app",
    _APP.value_class,
    "score",
    _HOUSEHOLD.entity_id,
    (_APP.segment_id,),
)
_GRANT = {"allowedMetrics": ["app_affinity_score_avg"]}


def _bind(question: str, catalog: GraphCatalog) -> BoundCall | GraphDecline:
    readable = readable_catalog(catalog, _GRANT)
    names = {s.name for s in readable.segments}
    rows = {name: values for name, values in demo_rows(catalog.segments).items() if name in names}
    return bind(question, readable, LabelIndex.from_rows(readable.segments, rows))


@pytest.mark.parametrize(
    "question",
    [
        "How many households are hidden youtube fans?",
        "How many households are churned hidden youtube fans?",
    ],
)
def test_a_hidden_segments_name_reads_as_an_unknown_word(question: str) -> None:
    with_hidden = _bind(question, replace(_BASE, segments=(*_BASE.segments, _HIDDEN), metrics=(_METRIC,)))
    without = _bind(question, replace(_BASE, metrics=(_METRIC,)))
    assert isinstance(without, GraphDecline), without
    assert with_hidden == without


def test_the_permitted_metric_still_answers_with_the_hidden_segment_present() -> None:
    catalog = replace(_BASE, segments=(*_BASE.segments, _HIDDEN), metrics=(_METRIC,))
    bound = _bind("What is the average youtube app affinity score?", catalog)
    assert isinstance(bound, BoundCall), bound
    assert bound.call["metrics"] == ["app_affinity_score_avg"]


def _with_part_of_value_parameter(name: str) -> GraphCatalog:
    """appAffinity readable only as part of the metric, its value parameter renamed ``name``."""
    renamed = replace(_APP.value_parameter, name=name)
    parameters = tuple(renamed if p.name == _APP.value_parameter.name else p for p in _APP.parameters)
    part_of = replace(_APP, value_parameter=renamed, parameters=parameters)
    others = tuple(s for s in _BASE.segments if s.name != _APP.name)
    return replace(_BASE, segments=(*others, part_of), metrics=(_METRIC,))


def test_a_value_parameter_of_a_segment_read_only_as_part_of_a_metric_is_an_unknown_word() -> None:
    grant = {"allowedMetrics": ["app_affinity_score_avg", "genreAffinity"]}

    def declined(catalog: GraphCatalog) -> GraphDecline:
        readable = readable_catalog(catalog, grant)
        names = {s.name for s in readable.segments}
        rows = {name: values for name, values in demo_rows(catalog.segments).items() if name in names}
        result = bind(
            "How many households are vendorapp comedy fans?", readable, LabelIndex.from_rows(readable.segments, rows)
        )
        assert isinstance(result, GraphDecline), result
        return result

    assert declined(_with_part_of_value_parameter("vendorapp")).reason == "unrecognised term 'vendorapp'"
    assert declined(_with_part_of_value_parameter("vendorapp")) == declined(_with_part_of_value_parameter("other"))


_SECRET = "https://example.test/affinity/id/app/secretapp"


def _with_secret_in_its_body() -> GraphCatalog:
    """A hidden segment whose body names a constant, and whose value parameter defaults to it, absent from the data."""
    document = copy.deepcopy(next(s for s in CATALOG_BODY["segments"] if s["name"] == "appAffinity"))
    document["segmentId"] = document["name"] = "appChurnedHidden"
    document["parameters"][0]["default"] = _SECRET
    document["body"]["sparql"]["pattern"].append(
        {"s": {"var": "a"}, "p": "https://example.test/affinity/schema/target", "o": {"iri": _SECRET}}
    )
    body = {**CATALOG_BODY, "segments": [*CATALOG_BODY["segments"], document]}
    return replace(parse_catalog(body), metrics=(_METRIC,))


@pytest.mark.parametrize(
    "question",
    [
        "What is the average secretapp app affinity score?",
        "How many households are secretapp fans?",
    ],
)
def test_a_constant_in_a_hidden_segments_body_is_not_a_known_value(question: str) -> None:
    with_hidden = _with_secret_in_its_body()
    assert "appChurnedHidden" in {s.name for s in with_hidden.segments}
    result = _bind(question, with_hidden)
    assert isinstance(result, GraphDecline), result
    assert result == _bind(question, replace(_BASE, metrics=(_METRIC,)))
