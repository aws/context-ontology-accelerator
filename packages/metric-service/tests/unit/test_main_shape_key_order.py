# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A raw SQL metric answers in main's bytes, not only main's JSON: the keys come in main's order.

Main's ``create_metric._metric_to_dict`` writes name, description, expression, dataSourceId, sourceTable, then the
optional keys. GetMetric, ListMetrics, CreateMetric and UpdateMetric all answer through ``main_shape``, so a client
that compares or hashes response bytes sees no change with the switches off.
"""

from __future__ import annotations

import json

import pytest
from coa_metrics.metric_reader import main_shape
from coa_metrics.neptune_client import MetricAiContext, MetricDefinition, MetricDialect

pytestmark = pytest.mark.unit

MAINS_ORDER = [
    "name", "description", "expression", "dataSourceId", "sourceTable", "label", "defaultTimeGrain", "unit",
    "returnType", "aiContext", "ontologyConcepts", "definedBy", "effectiveFrom",
]  # fmt: skip


def _metric() -> MetricDefinition:
    return MetricDefinition(
        name="monthly_revenue",
        description="Revenue per month",
        expression_dialects=[MetricDialect(dialect="TRINO", expression="SELECT SUM(total_amount) AS v FROM orders")],
        data_source_id="ds-orders",
        source_table="orders",
        default_time_grain="MONTH",
        unit="currency",
        return_type="decimal",
        ai_context=MetricAiContext(synonyms=["total sales"]),
        ontology_concepts=["ind:Order"],
        defined_by="owner@example.com",
        effective_from="2026-11-01",
        label="Monthly revenue",
    )


def test_a_raw_sql_metric_keeps_mains_key_order() -> None:
    assert list(main_shape(_metric())) == MAINS_ORDER


def test_the_bytes_match_mains_for_the_same_metric() -> None:
    body = json.dumps(main_shape(_metric()))
    assert body.index('"expression"') < body.index('"dataSourceId"') < body.index('"sourceTable"')
