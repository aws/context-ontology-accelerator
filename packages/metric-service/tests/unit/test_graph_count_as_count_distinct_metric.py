# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The console's graph COUNT, as a governed segment and as a COUNT_DISTINCT metric, answers the same.

The console's COUNT form saves a governed segment, and the Evaluate panel counts its members
(``metrics: [member_count]`` with the segment in the call). The same COUNT is also one metric record on the entity's
graph dataset: ``{measure: {agg: COUNT_DISTINCT, field: households.household}, filters: [{segment: appAffinity}]}``
with the segment's bound values. On the affinity graph demo both must answer the same, with the same SPARQL.

Both COUNT and COUNT_DISTINCT of the member IRI translate to a registered MEMBER_COUNT measure, retaining the
metric's filters and declarations. COUNT_DISTINCT of the fact IRI counts facts, including compile-only calls.
Only a runtime that fails is 503.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.constants import COMPILE_METRICS_RESOURCE
from coa_common.governed_model.catalog import Catalog
from coa_metrics.api import graph_source
from coa_metrics.governed_store import NeptuneEnvelopeStore

from . import h2_recorder as h2

pytestmark = [pytest.mark.unit]

YOUTUBE = {"app": "https://example.test/affinity/id/app/youtube", "minScore": "0.8"}
COUNT = "youtube_fan_households"
GROUPINGS = {"total": {}, "by-dma": {"groupBy": [{"field": "households.dma"}]}}


def _segment_count(grouping: dict[str, Any]) -> dict[str, Any]:
    """The Evaluate panel's call for the saved segment: member_count with the segment and its values."""
    segment = {"segment": "appAffinity", "params": {**YOUTUBE, "minScore": 0.8}}
    return {"entity": "household", "metrics": ["member_count"], "segments": [segment], **grouping}


def _metric_count(grouping: dict[str, Any]) -> dict[str, Any]:
    return {"entity": "household", "metrics": [COUNT], **grouping}


def _with_count_metric(aggregate: str = "COUNT_DISTINCT") -> None:
    catalog = Catalog(store=NeptuneEnvelopeStore([h2.NS]), require_segment_semantics=False)
    (segment,) = [s for s in catalog.segments(h2.NS) if s.name == "appAffinity"]
    document = {
        "name": COUNT,
        "description": "Households that love YouTube",
        "dataset": "households",
        "measure": {"agg": aggregate, "field": "households.household"},
        "filters": [{"segment": segment.segment_id, "values": YOUTUBE}],
    }
    catalog.create_metric(h2.NS, document, "author")


def _answers(grouping: dict[str, Any], aggregate: str = "COUNT_DISTINCT") -> tuple[dict[str, Any], dict[str, Any]]:
    with h2.built("graph-aggregates"):
        _with_count_metric(aggregate)
        segment = h2._send("POST", h2.EVALUATE, copy.deepcopy(_segment_count(grouping)))
        metric = h2._send("POST", h2.EVALUATE, copy.deepcopy(_metric_count(grouping)))
    return segment, metric


@pytest.mark.parametrize("grouping", sorted(GROUPINGS))
def test_the_segment_count_answers_nine_households(grouping: str) -> None:
    segment, _ = _answers(GROUPINGS[grouping])
    assert (segment["status"], segment["body"]["status"]) == (200, "ok"), segment
    if grouping == "total":
        assert segment["body"]["value"] == 9
    else:
        assert sum(g["value"] for g in segment["body"]["groups"]) == 9


@pytest.mark.parametrize("grouping", sorted(GROUPINGS))
@pytest.mark.parametrize("aggregate", ["COUNT", "COUNT_DISTINCT"])
def test_the_identity_metric_answers_row_for_row_as_the_segment_count(grouping: str, aggregate: str) -> None:
    segment, metric = _answers(GROUPINGS[grouping], aggregate)
    assert (metric["status"], metric["body"].get("status")) == (200, "ok"), metric
    keys = ("value", "groups", "overlap", "grain", "answerExecutions")
    assert {k: metric["body"].get(k) for k in keys} == {k: segment["body"].get(k) for k in keys}
    groups = segment["body"].get("groups")  # a named metric's read also carries its tabular rows (tabular.with_rows)
    expected = [[segment["body"]["value"]]] if groups is None else [[g["key"], g["value"]] for g in groups]
    assert metric["body"]["rows"] == expected


@pytest.mark.parametrize("grouping", sorted(GROUPINGS))
@pytest.mark.parametrize("aggregate", ["COUNT", "COUNT_DISTINCT"])
def test_the_identity_metric_runs_the_segment_counts_sparql(grouping: str, aggregate: str) -> None:
    segment, metric = _answers(GROUPINGS[grouping], aggregate)
    assert metric["body"].get("query") == segment["body"]["query"]


@pytest.mark.parametrize("grouping", sorted(GROUPINGS))
def test_a_distinct_fact_identity_counts_the_facts(grouping: str) -> None:
    with h2.built("graph-aggregates"):
        catalog = Catalog(store=NeptuneEnvelopeStore([h2.NS]), require_segment_semantics=False)
        document = {
            "name": "app_affinity_records_counted",
            "dataset": "app_affinity_records",
            "measure": {"agg": "COUNT_DISTINCT", "field": "app_affinity_records.affinity"},
        }
        catalog.create_metric(h2.NS, document, "author")
        call = _metric_count(GROUPINGS[grouping]) | {
            "metrics": [document["name"]],
            "filters": [{"dimension": "app_affinity_records.target", "operator": "equals", "values": [YOUTUBE["app"]]}],
        }
        answer = h2._send("POST", h2.EVALUATE, call)
    assert (answer["status"], answer["body"].get("status")) == (200, "ok"), answer
    if grouping == "total":
        assert answer["body"]["value"] == 24
    else:
        assert sum(g["value"] for g in answer["body"]["groups"]) == 24


def test_a_graph_runtime_that_fails_is_still_unavailable() -> None:
    def down(*files: object) -> object:
        raise OSError("the graph store is down")

    with patch.object(graph_source, "_runtime", return_value=SimpleNamespace(register_measures=down)):
        _, metric = _answers({})
    assert metric == {"status": 503, "body": {"message": "the metric catalog is unavailable; retry later"}}


def _fact_count_definition() -> dict[str, Any]:
    """A COUNT_DISTINCT of a fact dataset's identity, compiled without a fabricated key predicate."""
    catalog = Catalog(store=NeptuneEnvelopeStore([h2.NS]), require_segment_semantics=False)
    document = {
        "name": "app_affinity_records_counted",
        "dataset": "app_affinity_records",
        "measure": {"agg": "COUNT_DISTINCT", "field": "app_affinity_records.affinity"},
    }
    catalog.create_metric(h2.NS, document, "author")
    return _metric_count({}) | {"metrics": [document["name"]]}


def test_compile_metrics_compiles_a_distinct_fact_identity() -> None:
    with h2.built("graph-aggregates"):
        answer = h2._send("POST", COMPILE_METRICS_RESOURCE, _fact_count_definition())
    assert (answer["status"], answer["body"].get("status")) == (200, "ok"), answer
    assert "COUNT" in answer["body"]["query"]


def test_compile_metrics_on_a_graph_runtime_that_fails_is_still_unavailable() -> None:

    def down(*files: object) -> object:
        raise OSError("the graph store is down")

    with (
        h2.built("graph-aggregates"),
        patch.object(graph_source, "_runtime", return_value=SimpleNamespace(register_measures=down)),
    ):
        _with_count_metric()
        answer = h2._send("POST", COMPILE_METRICS_RESOURCE, _metric_count({}))
    assert answer == {"status": 503, "body": {"message": "the metric catalog is unavailable; retry later"}}
