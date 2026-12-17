# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A fragment metric whose NUMBER bound is not a number reads on every route that shows fragments.

An OSI import keeps such a bound as written and warns that it sets no bound (``maximum: true``, say). A fragment
metric is a governed envelope: GetMetric and ListMetrics answer it in ``model`` and ``models`` (``view=metrics``,
v0.3.11's view, shows raw SQL metrics only, so it is 404 there), and ExportOsi, the metric-record export and the Ossie
export carry it.
"""

from __future__ import annotations

import json

import pytest
import yaml
from coa_common.fragment_contract import Filter, FragmentSpec, MetricParameter
from coa_metrics import governed_store, ossie
from coa_metrics.api.metric_writer import MetricWriter
from coa_metrics.neptune_client import MetricDefinition

from . import golden_compat as gc
from . import h2_recorder as h2

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

EXPORT_OSI = "/namespaces/{namespaceId}/export-osi"
EXPORT_RECORDS = "/namespaces/{namespaceId}/export-metrics?documentFormat=metric-records"
EXPORT_OSSIE = "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie"


def _stored() -> None:
    fragment = FragmentSpec(
        member_key="c.customer_unique_id",
        filters=[Filter("c.score", "gt", param="n")],
        parameters=[MetricParameter("n", "number", default="5", maximum=True)],
    )
    metric = MetricDefinition(name="bounded", description="Customers above n", data_source_id="ds-1",
                              source_table="customers", expression_dialects=[], fragment=fragment,
                              defined_by="coa-demo@example.com")  # fmt: skip
    MetricWriter(gc.NAMESPACE).create(metric, "coa-demo@example.com")


def test_get_list_and_export_answer_a_metric_whose_bound_is_not_a_number() -> None:
    with h2.built("legacy-osi"), h2._caller(None):
        _stored()
        default = h2._send("GET", h2.METRIC, name="bounded", query={"view": "metrics"})
        got = h2._send("GET", h2.METRIC, name="bounded", query={"view": "models"})
        listed = h2._send("GET", h2.METRICS, query={"view": "models"})
        osi = h2._send("GET", EXPORT_OSI)
        exported = h2._send("GET", EXPORT_RECORDS, query={"name": "bounded"})
    assert default["status"] == 404, default  # a fragment metric: v0.3.11's view does not read it
    assert got["status"] == 200 and got["body"]["model"]["name"] == "bounded", got
    assert listed["status"] == 200 and "bounded" in {m["name"] for m in listed["body"]["models"]}, listed
    assert osi["status"] == 200, osi
    assert "bounded" in [m["name"] for m in yaml.safe_load(osi["body"]["content"])["metrics"]]
    assert exported["status"] == 200, exported
    assert [r["name"] for r in json.loads(exported["body"]["content"])["metrics"]] == ["bounded"]


def test_the_ossie_export_with_fragment_metrics_writes_a_metric_whose_bound_is_not_a_number() -> None:
    with h2.built("legacy-osi"), h2._caller(None):
        _stored()
        exported = h2._send("GET", EXPORT_OSSIE, query={"fragmentMetrics": "true"})
    assert exported["status"] == 200, exported
    assert "bounded" in {m["name"] for m in ossie.load(exported["body"]["content"])["metrics"]}


def _stored_as_envelope() -> None:
    fragment = FragmentSpec(
        member_key="c.customer_unique_id",
        filters=[Filter("c.score", "gt", param="n")],
        parameters=[MetricParameter("n", "number", default="5", maximum=True)],
    )
    store = governed_store.NeptuneEnvelopeStore([gc.NAMESPACE])
    document = {
        "name": "bounded",
        "description": "Customers above n",
        "measure": {"fragment": {"spec": fragment.to_dict(), "sourceTable": "customers", "dataSourceId": "ds-1"}},
    }
    store.put((gc.NAMESPACE, "metric", "01JBOUNDED00000000000000000"[:26]), document, 1, {"definedBy": "P"})
    store.flush()


def test_the_model_view_of_an_envelope_keeps_the_bound_as_stored() -> None:
    with h2.built("legacy-osi"), h2._caller(None):
        _stored_as_envelope()
        got = h2._send("GET", h2.METRIC, name="bounded", query={"view": "models"})
    assert got["status"] == 200, got
    assert got["body"]["model"]["fragment"]["spec"]["parameters"][0]["maximum"] is True, got
