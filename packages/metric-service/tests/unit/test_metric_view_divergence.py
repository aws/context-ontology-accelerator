# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The divergence rule: when the old subject and a governed metric's projection disagree, the old
subject wins in the metric view.

A governed SQL-statement metric's old subject is its projection, which GetMetric, ListMetrics and Tier 1 read. A
writer that knows only the old form (today's UpdateMetric, or release N after a rollback) rewrites that subject and
leaves the envelope as it was. The view then serves what those readers serve: the old subject's definition, under
the governed metric's own id. A governed metric whose old subject is gone is gone from the view too.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics import ossie
from coa_metrics.neptune_client import MetricDialect, MetricNeptuneClient

from . import golden_compat as gc
from . import h2_recorder as h2
from .test_metric_view_ossie_export import _metrics

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

EXPORT = "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie"


def _governed_copy() -> dict[str, Any]:
    """legacy-osi's export, imported into an empty namespace: there its SQL metrics are governed (with projections)."""
    with h2.built("legacy-osi"):
        content = h2._send("GET", EXPORT)["body"]["content"]
    imported = h2._send("POST", gc.ROUTES["ossie"], {"content": content})
    assert imported["status"] == 200, imported
    exported = h2._send("GET", EXPORT)
    assert exported["status"] == 200, exported
    return _metrics(ossie.load(exported["body"]["content"]))


def _statement(entry: dict[str, Any]) -> dict[str, Any]:
    """A native Ossie metric's COA entry holds ``sqlStatement``; a model-extension one holds it under ``measure``."""
    statement: dict[str, Any] = entry.get("sqlStatement") or entry["measure"]["sqlStatement"]
    return statement


def test_an_edit_only_the_old_store_saw_is_what_the_export_serves() -> None:
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        before = _governed_copy()["active_customers"]
        client = MetricNeptuneClient()
        metric = client.get_metric(gc.NAMESPACE, "active_customers")
        assert metric is not None
        edited = "SELECT COUNT(DISTINCT customer_id) FROM public.customers WHERE last_order_date >= CURRENT_DATE - 30"
        metric.expression_dialects = [MetricDialect("POSTGRESQL", edited)]
        client.update_metric(gc.NAMESPACE, "active_customers", metric)  # what today's UpdateMetric writes
        after = _metrics(ossie.load(h2._send("GET", EXPORT)["body"]["content"]))["active_customers"]
    assert _statement(after)["dialects"] == {"POSTGRESQL": edited}
    assert after["metricId"] == before["metricId"]
    assert after["aiContext"] == before["aiContext"]


def test_a_governed_metric_whose_old_subject_is_gone_is_not_exported() -> None:
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        assert "active_customers" in _governed_copy()
        assert MetricNeptuneClient().delete_metric(gc.NAMESPACE, "active_customers")
        after = _metrics(ossie.load(h2._send("GET", EXPORT)["body"]["content"]))
    assert "active_customers" not in after
    assert "total_revenue" in after


def test_an_agreeing_governed_metric_is_served_from_its_envelope() -> None:
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        first = _governed_copy()
        again = _metrics(ossie.load(h2._send("GET", EXPORT)["body"]["content"]))
    assert again == first
