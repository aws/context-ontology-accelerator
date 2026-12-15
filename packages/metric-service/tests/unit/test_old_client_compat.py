# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Old-client compatibility of metric responses: `expression` is on every metric main-shape lists.

A client generated before fragments assumes `expression`, `dataSourceId` and `sourceTable`
on every metric. Legacy SQL records keep that exact response shape. A fragment metric has no
`expression`, so it is read through `view=model` only.
"""

from __future__ import annotations

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_metrics.api.create_metric import _metric_to_dict
from coa_metrics.neptune_client import MetricDefinition, MetricDialect, MetricNeptuneClient

from . import golden_compat as gc
from . import h2_recorder as h2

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


def _store_a_sql_metric_either_side_of_a_fragment_metric() -> None:
    client = MetricNeptuneClient()
    sql = [MetricDialect(dialect="ANSI_SQL", expression="SELECT 1")]
    for name, dialects, fragment in (
        ("a_total", sql, None),
        ("b_members", [], FragmentSpec(member_key="c.customer_unique_id")),
        ("c_total", sql, None),
    ):
        client.create_metric(
            gc.NAMESPACE,
            MetricDefinition(
                name=name,
                description=name,
                expression_dialects=dialects,
                data_source_id="ds-1",
                source_table="members_t",
                fragment=fragment,
            ),
        )


@pytest.mark.real_metric_grants
@pytest.mark.parametrize("allowed", [None, ["a_total", "b_members", "c_total"]])
def test_the_main_shape_list_leaves_out_a_fragment_metric_and_pages_over_the_rest(allowed: list[str] | None) -> None:
    scope = {"sourceTable": "members_t"}
    with h2.built("legacy-osi"), h2._caller(allowed):
        _store_a_sql_metric_either_side_of_a_fragment_metric()
        first = h2._send("GET", h2.METRICS, query={**scope, "maxResults": "1"})
        second = h2._send(
            "GET", h2.METRICS, query={**scope, "maxResults": "1", "nextToken": first["body"]["nextToken"]}
        )
        every = h2._send("GET", h2.METRICS, query=scope)
    assert [m["name"] for m in first["body"]["metrics"]] == ["a_total"], first
    assert [m["name"] for m in second["body"]["metrics"]] == ["c_total"], second
    assert [m["name"] for m in every["body"]["metrics"]] == ["a_total", "c_total"], every
    assert all("expression" in m for m in every["body"]["metrics"]), every
