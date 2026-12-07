# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Old-client compatibility of metric responses: `expression` is on every metric.

A client generated before fragments assumes `expression`, `dataSourceId` and `sourceTable`
on every metric. Legacy SQL records keep that exact response shape; a fragment metric is not in
this shape at all: it reads through `view=model`.
"""

from __future__ import annotations

import pytest
from coa_metrics.api.create_metric import _metric_to_dict
from coa_metrics.neptune_client import MetricDefinition, MetricDialect

pytestmark = pytest.mark.unit


def test_legacy_sql_metric_response_keeps_the_pre_fragment_shape() -> None:
    metric = MetricDefinition(
        name="monthly_revenue",
        description="Total revenue",
        expression_dialects=[MetricDialect(dialect="ANSI_SQL", expression="SELECT SUM(total) FROM orders")],
        data_source_id="ds-abc123",
        source_table="orders",
    )

    assert _metric_to_dict(metric) == {
        "name": "monthly_revenue",
        "description": "Total revenue",
        "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "SELECT SUM(total) FROM orders"}]},
        "dataSourceId": "ds-abc123",
        "sourceTable": "orders",
    }
