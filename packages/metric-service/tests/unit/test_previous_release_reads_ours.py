# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the previous release (v0.3.6) does with what this release writes, so a rollback is safe (C1, C2).

C1: an OSI 1.0 export holding a fragment metric is refused whole by v0.3.6, naming the record and the field; never
half-imported. C2: an import plan this release writes for SQL metrics is one v0.3.6 reads; a plan holding a fragment
metric, which v0.3.6 cannot store, is refused by its schema version before any of it is applied.
"""

from __future__ import annotations

import json

import pytest
from coa_metrics.api.export_osi import _build_osi_document
from coa_metrics.api.import_job_store import MetricDisposition
from coa_metrics.api.import_plan_payload import (
    OffsetPlanPayload,
    PlannedMetric,
    canonical_plan_payload_bytes,
    parse_plan_payload,
)
from coa_metrics.neptune_client import MetricDefinition, MetricDialect
from coa_metrics.osi_parser import serialize_osi_yaml

from . import previous_release
from .test_osi_fragment_roundtrip import _fragment_metric

pytestmark = pytest.mark.unit


def _sql_metric(name: str = "order_count") -> MetricDefinition:
    return MetricDefinition(
        name=name,
        description="Orders placed",
        expression_dialects=[MetricDialect(dialect="trino", expression="SELECT COUNT(order_id) FROM orders")],
        data_source_id="ds-1",
        source_table="orders",
    )


def _plan(*definitions: MetricDefinition) -> bytes:
    entries = tuple(
        PlannedMetric(source_index=i, name=d.name, disposition=MetricDisposition.CREATE, definition=d)
        for i, d in enumerate(definitions)
    )
    return canonical_plan_payload_bytes(OffsetPlanPayload(offset=0, entries=entries))


class TestOsiExportWithAFragmentMetric:
    def test_v0_3_6_refuses_the_whole_file_naming_the_fragment_record(self) -> None:
        old = previous_release.load("osi_parser")
        text = serialize_osi_yaml(_build_osi_document([_sql_metric(), _fragment_metric()]))
        result = old.parse_osi_yaml(text)
        assert not result.success
        assert [(e.path, e.message) for e in result.errors] == [
            ("$.metrics[1].expression.dialects", "At least one dialect expression is required")
        ]

    def test_without_the_fragment_metric_v0_3_6_reads_the_same_export(self) -> None:
        old = previous_release.load("osi_parser")
        result = old.parse_osi_yaml(serialize_osi_yaml(_build_osi_document([_sql_metric()])))
        assert result.success, result.errors
        (metric,) = result.document.metrics
        assert (metric.name, [d.expression for d in metric.expression]) == (
            "order_count",
            ["SELECT COUNT(order_id) FROM orders"],
        )


class TestImportPlans:
    def test_v0_3_6_reads_a_plan_of_sql_metrics_this_release_writes(self) -> None:
        old = previous_release.load("import_plan_payload")
        payload = _plan(_sql_metric("order_count"), _sql_metric("revenue"))
        plan = old.parse_plan_payload(payload)
        assert [(e.name, e.disposition.value) for e in plan.entries] == [
            ("order_count", "CREATE"),
            ("revenue", "CREATE"),
        ]
        assert plan.entries[0].definition.expression_dialects == _sql_metric().expression_dialects
        assert old.canonical_plan_payload_bytes(plan) == payload  # the same bytes, so the same digest

    def test_v0_3_6_refuses_a_plan_holding_a_fragment_metric_by_its_schema_version(self) -> None:
        old = previous_release.load("import_plan_payload")
        with pytest.raises(ValueError, match="unsupported offset plan payload schema version 4"):
            old.parse_plan_payload(_plan(_sql_metric(), _fragment_metric()))

    def test_this_release_reads_both_plan_versions(self) -> None:
        sql_only = parse_plan_payload(_plan(_sql_metric()))
        assert sql_only.entries[0].definition.fragment is None
        mixed = parse_plan_payload(_plan(_sql_metric(), _fragment_metric()))
        assert mixed.entries[1].definition.fragment == _fragment_metric().fragment

    def test_a_sql_only_plan_carries_no_fragment_key(self) -> None:
        raw = json.loads(_plan(_sql_metric()))
        assert raw["schemaVersion"] == 2
        assert "fragment" not in raw["entries"][0]["definition"]

    def test_a_schema_2_plan_with_a_null_fragment_key_is_still_read(self) -> None:
        """Earlier builds of this release wrote "fragment": null on SQL metrics; their in-flight plans still apply."""
        raw = json.loads(_plan(_sql_metric()))
        raw["entries"][0]["definition"]["fragment"] = None
        plan = parse_plan_payload(json.dumps(raw).encode())
        assert plan.entries[0].definition.fragment is None
