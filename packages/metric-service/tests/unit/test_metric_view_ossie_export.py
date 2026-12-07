# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Ossie export reads metric-store SQL metrics through the one metric view.

Nothing is moved. A metric-store SQL metric is shown as the governed SQL-statement metric it would be,
under an id derived from its namespace and name, so it exports like a governed one, with every field it holds. It
is no longer a ``legacy_metric`` loss. By default a fragment metric stays a ``fragment_metric`` loss; with
``fragmentMetrics=true`` it is exported with its record in its COA entry (test_ossie_fragment_metrics.py). The
caller's grant applies as it does to governed metrics: a hidden metric is left out, unnamed.
Importing the file into another namespace is a copy: there the metrics are governed and answer through their
projection.
"""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics import ossie
from coa_metrics.governed_store import metric_store_id
from coa_metrics.neptune_client import MetricDefinition, MetricDialect, MetricNeptuneClient

from . import golden_compat as gc
from . import h2_recorder as h2

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

ULID = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")


def _export(world: str, allowed: list[str] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """The world's Ossie export: (the document, the route's answer)."""
    with h2.built(world), h2._caller(allowed):
        answer = h2._send("GET", "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie")
    assert answer["status"] == 200, answer
    return ossie.load(answer["body"]["content"]), answer["body"]


def _metrics(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Every exported metric's COA entry: a native Ossie metric's, or the model extension's (a non-exact dialect)."""
    out = {m["name"]: _coa(m)["metric"] for m in doc.get("metrics", []) if "metric" in _coa(m)}  # not a fragment's
    out |= {m["name"]: m for m in _coa(doc).get("metrics", [])}
    return out


def _coa(item: dict[str, Any]) -> dict[str, Any]:
    payloads = [json.loads(e["data"]) for e in item.get("custom_extensions", []) if e["vendor_name"] == "COA"]
    assert len(payloads) == 1, item
    payload: dict[str, Any] = payloads[0]
    return payload


def test_a_metric_store_metric_has_one_id_derived_from_its_namespace_and_name() -> None:
    first = metric_store_id("N1", "total_revenue")
    assert ULID.match(first)
    assert first == metric_store_id("N1", "total_revenue")
    assert first != metric_store_id("N2", "total_revenue")
    assert first != metric_store_id("N1", "total_revenues")


def test_metric_store_sql_metrics_are_in_the_ossie_export_with_every_field() -> None:
    doc, answer = _export("legacy-osi")
    metrics = _metrics(doc)
    assert {"total_revenue", "active_customers", "avg_order_value", "order_count"} <= set(metrics)
    revenue = metrics["total_revenue"]
    assert ULID.match(revenue["metricId"])  # the OSI 1.0 import wrote it governed, under an id of its own
    assert revenue["sqlStatement"]["dataSourceId"] and revenue["sqlStatement"]["sourceTable"]
    active = metrics["active_customers"]
    assert active["aiContext"]["synonyms"] == ["engaged customers", "active users"]
    assert active["effectiveFrom"] and active["returnType"] == "integer"
    reasons = {(loss["object"], loss["reason"]) for loss in answer["losses"]}
    assert not [r for r in reasons if r[1] == "legacy_metric"], reasons
    assert ("metric:paid_with", "fragment_metric") in reasons


def test_a_metric_only_main_wrote_is_exported_under_the_id_derived_from_its_namespace_and_name() -> None:
    doc, answer = _export("sql-demo-mixed")
    household = _metrics(doc)["household_total"]
    assert household["metricId"] == metric_store_id(gc.NAMESPACE, "household_total")
    statement = household.get("sqlStatement") or household["measure"]["sqlStatement"]
    assert statement["sourceTable"] == "households"
    assert ("metric:household_total", "legacy_metric") not in {(x["object"], x["reason"]) for x in answer["losses"]}


def test_the_dialects_keep_their_stored_order() -> None:
    doc, _ = _export("legacy-osi")
    with h2.built("legacy-osi"):
        stored = MetricNeptuneClient().get_metric(gc.NAMESPACE, "total_revenue")
    assert stored is not None
    order = [d.dialect for d in stored.expression_dialects]
    statement = _metrics(doc)["total_revenue"]["sqlStatement"]
    native = next(m for m in doc["metrics"] if m["name"] == "total_revenue")["expression"]["dialects"]
    kept = statement.get("dialectOrder") or sorted([*statement["dialects"], *(d["dialect"] for d in native)])
    assert kept == order


def test_governed_and_metric_store_metrics_export_side_by_side() -> None:
    doc, _ = _export("sql-metrics-mixed")
    assert {"revenue", "order_count", "total_revenue", "active_customers"} <= set(_metrics(doc))


def test_a_metric_the_grant_hides_is_left_out_and_not_named() -> None:
    doc, answer = _export("legacy-osi", allowed=["total_revenue"])
    assert set(_metrics(doc)) == {"total_revenue"}
    assert "active_customers" not in json.dumps(answer)


def test_a_hidden_metric_the_view_cannot_read_is_named_in_no_log_line(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """The view leaves out a metric-store metric the governed model can't read (here one naming TRINO twice). The view
    is built before the grant applies, so for a caller the grant hides it from, the view must not name it either: in
    stdlib logs or structlog's printed lines."""
    twice = MetricDefinition(
        name="twice_trino",
        description="Two TRINO statements",
        expression_dialects=[
            MetricDialect("TRINO", "SELECT 1 FROM orders"),
            MetricDialect("TRINO", "SELECT 2 FROM orders"),
        ],
        data_source_id="ds-1",
        source_table="orders",
    )
    with h2.built("legacy-osi"):
        MetricNeptuneClient().create_metric(gc.NAMESPACE, twice)
        capsys.readouterr()
        with h2._caller(["total_revenue"]):
            answer = h2._send("GET", "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie")
        printed = capsys.readouterr()
    assert answer["status"] == 200, answer
    assert "twice_trino" not in caplog.text + printed.out + printed.err


def test_importing_the_export_into_an_empty_namespace_copies_the_metrics() -> None:
    doc, _ = _export("legacy-osi")
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        imported = h2._send("POST", gc.ROUTES["ossie"], {"content": ossie.dump(doc)})
        assert imported["status"] == 200, imported
        copied = h2._send("GET", h2.METRIC, name="active_customers")
    assert copied["status"] == 200, copied
    metric = copied["body"]["metric"]
    assert metric["expression"]["dialects"][0]["expression"].startswith("SELECT COUNT(DISTINCT customer_id)")
    assert metric["aiContext"]["synonyms"] == ["engaged customers", "active users"]


def test_a_metric_store_that_cannot_be_read_is_a_503() -> None:
    with (
        h2.built("sql-demo-mixed"),
        patch.object(MetricNeptuneClient, "get_metrics_bulk", side_effect=RuntimeError("Neptune unavailable")),
    ):
        answer = h2._send("GET", "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie")
    assert answer == {"status": 503, "body": {"message": "the metric catalog is unavailable; retry later"}}
