# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A name held by a metric-store metric and a governed metric at once (a shadow an earlier build could store).

New writes can't make one; a deployment of an earlier build may hold one. The metric-store copy is the metric of that
name: GetMetric and ListMetrics answer it, and the exports write it and name the governed one as a ``shadowed_metric``
loss. EvaluateMetrics, which reads governed metrics only, still answers the governed one, unchanged, and names the
shadow in an additive ``shadowed_metric`` warning. A governed segment sharing a metric's name is no shadow.
"""

from __future__ import annotations

import copy
import dataclasses
import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_metrics import neptune_client
from coa_metrics.api import evaluate_metrics
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricDefinition, MetricDialect, MetricNeptuneClient

from . import h2_recorder as h2
from .test_graph_metric_segment_filter import UNFILTERED, YOUTUBE, _with_filtered_metric

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

EXPORT_OSSIE = "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie"
EXPORT_NATIVE = "/namespaces/{namespaceId}/export-metrics?documentFormat=coa-native"
APP_AFFINITY = {"segment": "appAffinity", "params": {**YOUTUBE, "minScore": 0.8}}


def _seed_metric_store(name: str, description: str) -> None:
    """A metric-store metric written as an earlier build could: past the store's own name check.

    In the SQL world it is a copy of the metric store's total_revenue, which the exports already write.
    """
    client = MetricNeptuneClient()
    template = client.get_metric(h2.NS, "total_revenue")
    metric = (
        dataclasses.replace(template, name=name, description=description)
        if template is not None
        else MetricDefinition(
            name=name,
            description=description,
            data_source_id="S1",
            source_table="orders",
            expression_dialects=[MetricDialect(dialect="TRINO", expression="SELECT COUNT(*) FROM orders")],
        )
    )
    client._ensure_base_vocabulary(h2.NS)
    triples = "\n".join(client._build_triples(h2.NS, metric))
    graph = neptune_client._iri(neptune_client._named_graph(h2.NS))
    neptune_client._sparql_update(f"INSERT DATA {{ GRAPH {graph} {{\n{triples}\n}} }}")


def _losses(answer: dict[str, Any]) -> set[tuple[str, str]]:
    return {(loss["object"], loss["reason"]) for loss in answer["body"]["losses"]}


def test_get_and_list_answer_the_metric_store_copy() -> None:
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        _seed_metric_store("revenue", "the metric store's revenue")
        got = h2._send("GET", h2.METRIC, name="revenue")
        listed = h2._send("GET", h2.METRICS)
    assert got["status"] == 200 and got["body"]["metric"]["description"] == "the metric store's revenue", got
    named = [m for m in listed["body"]["metrics"] if m["name"] == "revenue"]
    assert [m["description"] for m in named] == ["the metric store's revenue"], named


def test_evaluate_answers_the_governed_metric_unchanged_and_names_the_shadow() -> None:
    call = {"entity": "household", "metrics": [UNFILTERED]}
    with h2.built("graph-aggregates"), h2._caller(None):
        _with_filtered_metric()
        before = h2._send("POST", h2.EVALUATE, copy.deepcopy(call))
        _seed_metric_store(UNFILTERED, "the metric store's dma_count")
        after = h2._send("POST", h2.EVALUATE, copy.deepcopy(call))
    assert before["body"]["status"] == after["body"]["status"] == "ok", (before, after)
    assert after["body"]["value"] == before["body"]["value"]
    assert "warnings" not in before["body"]
    assert after["body"]["warnings"] == [
        {
            "code": "shadowed_metric",
            "metric": UNFILTERED,
            "message": f"the metric store also holds a metric named '{UNFILTERED}'; GetMetric shows that copy",
        }
    ]


@pytest.fixture()
def neptune() -> None:
    """Named so conftest runs the real governed delete; the h2 world is the store."""


def test_the_name_is_deleted_as_one_metric_and_the_shadow_goes_with_it(neptune: None) -> None:
    """DeleteMetric removes both definitions of a name the governed model and the metric store share, so the name is
    gone and no export names a shadow."""
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        _seed_metric_store("revenue", "the metric store's revenue")
        deleted = h2._send("DELETE", h2.METRIC, name="revenue")
        got = h2._send("GET", h2.METRIC, name="revenue")
        ossie = h2._send("GET", EXPORT_OSSIE)
        governed_after = {
            m.name for m in Catalog(store=NeptuneEnvelopeStore([h2.NS]), require_segment_semantics=False).metrics(h2.NS)
        }
    assert "revenue" not in governed_after
    assert deleted["status"] == 204 and got["status"] == 404, (deleted, got)

    assert not {loss for loss in _losses(ossie) if loss[0] == "metric:revenue"}, ossie["body"]["losses"]


def test_a_governed_segment_sharing_a_metric_s_name_is_no_shadow() -> None:
    """A metric-store metric named as a governed segment: the segment still evaluates, and nothing is shadowed."""
    call = {"entity": "household", "metrics": [UNFILTERED], "segments": [APP_AFFINITY]}
    with h2.built("graph-aggregates"), h2._caller(None):
        _with_filtered_metric()
        before = h2._send("POST", h2.EVALUATE, copy.deepcopy(call))
        _seed_metric_store("appAffinity", "a metric named as a segment")
        after = h2._send("POST", h2.EVALUATE, copy.deepcopy(call))
        native = h2._send("GET", EXPORT_NATIVE)
    assert before["body"]["status"] == after["body"]["status"] == "ok", (before, after)
    assert after["body"]["value"] == before["body"]["value"] and "warnings" not in after["body"]
    assert not {obj for obj, reason in _losses(native) if reason == "shadowed_metric"}, native["body"]["losses"]
    assert any(d["kind"] == "segment" and d["document"]["name"] == "appAffinity"
               for d in json.loads(native["body"]["content"])["documents"])  # fmt: skip


def test_a_shadow_the_grant_hides_is_named_in_no_export_loss() -> None:
    """A caller who may not read revenue sees no loss naming it, shadow or not: hidden answers as missing."""
    with h2.built("sql-metrics-mixed"), h2._caller(["order_count"]):
        _seed_metric_store("revenue", "the metric store's revenue")
        ossie = h2._send("GET", EXPORT_OSSIE)
        native = h2._send("GET", EXPORT_NATIVE)
    assert ossie["status"] == 200 and native["status"] == 200, (ossie, native)
    named = [loss for answer in (ossie, native) for loss in answer["body"]["losses"] if "revenue" in loss["object"]]
    assert named == [], named


def test_a_sql_statement_metric_and_its_own_projection_are_no_shadow() -> None:
    """A governed SQL-statement metric's metric-store subject is its own projection: never hidden, never named."""
    with h2.built("sql-metrics-mixed"), h2._caller(None):  # the OSI 1.0 import wrote total_revenue governed
        ossie = h2._send("GET", EXPORT_OSSIE)
        native = h2._send("GET", EXPORT_NATIVE)
        adopted = Catalog(store=NeptuneEnvelopeStore([h2.NS]), require_segment_semantics=False)
        warned = evaluate_metrics._with_shadow_warnings(
            {"status": "ok", "value": 1}, adopted, h2.NS, {"metrics": ["total_revenue"]}
        )
    assert ("metric:total_revenue", "shadowed_metric") not in _losses(ossie) | _losses(native)
    assert "total_revenue" in {m["name"] for m in json.loads(ossie["body"]["content"])["metrics"]}
    assert "warnings" not in warned


def test_the_shadow_check_is_skipped_once_the_call_s_deadline_is_spent() -> None:
    """The note is best effort: a call with no time left answers as computed, without another store read."""
    spent = MagicMock()
    spent.expired.return_value = True
    spent.remaining_s.return_value = 0.0
    catalog = MagicMock()
    catalog.metrics.return_value = [MagicMock(measure=object())]
    catalog.metrics.return_value[0].name = UNFILTERED
    with patch.object(MetricNeptuneClient, "get_metric", side_effect=AssertionError("read past the deadline")):
        answer = evaluate_metrics._with_shadow_warnings(
            {"status": "ok", "value": 3}, catalog, h2.NS, {"metrics": [UNFILTERED]}, spent
        )
    assert answer == {"status": "ok", "value": 3}
