# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 reads a segment under a grant by the metric service's rule, whatever catalog it is handed.

A segment is readable when the grant names it, or as part of a permitted metric whose definition filters on it.
Sharing a permitted metric's value class is not enough: in report mode the catalog lists segments the grant hides,
and serve has no report mode.
"""

from __future__ import annotations

import copy
from dataclasses import replace

import pytest
from coa_serve.tier1.graph.binder import GraphDecline, bind
from coa_serve.tier1.graph.catalog import parse_catalog
from coa_serve.tier1.graph.labels import LabelIndex
from coa_serve.tier1.graph.route import readable_catalog

from .graph_tier1_fakes import CATALOG_BODY, demo_rows

pytestmark = pytest.mark.unit

_GRANT = {"allowedMetrics": ["app_affinity_score_avg"]}


def _catalog(*, filters: list[dict] | None = None):
    body = copy.deepcopy(CATALOG_BODY)
    app = next(s for s in body["segments"] if s["name"] == "appAffinity")
    metric = {
        "metricId": "metric-1",
        "name": "app_affinity_score_avg",
        "measure": {"agg": "AVG", "field": "affinity.score"},
    }
    body["metrics"] = [{**metric, **({"filters": filters} if filters else {})}]
    body["metricFilterFields"] = [
        {
            "metricId": "metric-1",
            "entityId": app["scope"]["entityId"],
            "field": "app",
            "entityClass": app["parameters"][0]["entityClass"],
        }
    ]
    hidden = copy.deepcopy(app)
    hidden["segmentId"] = hidden["name"] = "appChurnedHidden"
    body["segments"].append(hidden)
    return parse_catalog(body)


def _names(catalog) -> set[str]:
    return {s.name for s in catalog.segments}


def test_a_segment_that_only_shares_the_permitted_metric_s_value_class_is_absent() -> None:
    readable = readable_catalog(_catalog(), _GRANT)
    assert [m.name for m in readable.metrics] == ["app_affinity_score_avg"]
    assert _names(readable) == set()


def test_a_segment_the_permitted_metric_filters_on_is_readable_as_part_of_it() -> None:
    readable = readable_catalog(_catalog(filters=[{"segment": "appAffinity", "values": {}}]), _GRANT)
    assert _names(readable) == {"appAffinity"}
    assert not readable.can_evaluate(next(iter(readable.segments)))


def test_a_segment_readable_only_as_part_of_a_metric_is_not_counted() -> None:
    """Its values name the metric's filter, but asking for its own count declines without naming the segment."""
    readable = readable_catalog(_catalog(filters=[{"segment": "appAffinity", "values": {}}]), _GRANT)
    labels = LabelIndex.from_rows(readable.segments, demo_rows(readable.segments))
    decline = bind("How many households have YouTube above 0.8?", readable, labels)
    assert isinstance(decline, GraphDecline)
    assert decline.reason.startswith("no segment counts")
    assert decline.recognised == ()


def test_a_segment_the_grant_names_is_readable_and_evaluable() -> None:
    readable = readable_catalog(_catalog(), {"allowedMetrics": ["app_affinity_score_avg", "appAffinity"]})
    assert _names(readable) == {"appAffinity"}
    assert readable.can_evaluate(next(iter(readable.segments)))


def test_no_grant_reads_every_segment() -> None:
    catalog = _catalog()
    assert readable_catalog(catalog, {}) == catalog
    assert readable_catalog(replace(catalog), None) == catalog
