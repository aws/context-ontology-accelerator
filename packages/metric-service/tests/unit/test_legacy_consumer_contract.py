# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A consumer built against the pre-fragment model reads every metric on a ListMetrics page.

Before fragments, the Smithy ``MetricDefinition`` required ``name``, ``description``,
``expression``, ``dataSourceId`` and ``sourceTable``. A strict client generated from that
model rejects any list item without ``expression``, so one fragment metric on a page breaks
the whole page for it. A fragment metric is a governed envelope that the ``metrics`` member never
lists (it answers only in ``models``), so such a client reads every page of a namespace that
holds both kinds.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_metrics.api.list_metrics import handler
from coa_metrics.api.metric_writer import MetricWriter
from coa_metrics.neptune_client import MetricDefinition, MetricDialect
from pydantic import BaseModel, ConfigDict

from . import h2_recorder as h2

pytestmark = pytest.mark.unit


class _LegacyDialect(BaseModel):
    dialect: str
    expression: str


class _LegacyExpression(BaseModel):
    dialects: list[_LegacyDialect]


class _LegacyMetric(BaseModel):
    """The required members of the pre-fragment Smithy MetricDefinition."""

    model_config = ConfigDict(extra="allow")
    name: str
    description: str
    expression: _LegacyExpression
    dataSourceId: str  # noqa: N815 - wire name
    sourceTable: str  # noqa: N815 - wire name


def _page() -> list[MetricDefinition]:
    legacy = MetricDefinition(
        name="monthly_revenue",
        description="Total revenue",
        expression_dialects=[MetricDialect(dialect="TRINO", expression="SELECT SUM(total) FROM orders")],
        data_source_id="ds-abc123",
        source_table="orders",
    )
    fragment = MetricDefinition(
        name="bought_category",
        description="Members who bought a category",
        expression_dialects=[],
        data_source_id="ds-abc123",
        source_table="customers",
        fragment=FragmentSpec(member_key="c.customer_unique_id"),
    )
    return [legacy, fragment]


def _listed(metrics: list[MetricDefinition]) -> list[dict]:
    """The ``metrics`` member as ``view=metrics`` reads this mocked store. The default view leaves out a record with
    no SQL body (this fixture's fragment record); every other entry of its ``metrics`` is the same bytes
    (``test_metric_view_model.test_the_default_list_answers_v0_3_11_s_metrics_unchanged_beside_every_kind``)."""
    with patch("coa_metrics.api.list_metrics._get_neptune") as neptune:
        neptune.return_value.list_metrics.return_value = metrics
        event = {"pathParameters": {"namespaceId": "test-ns"}, "queryStringParameters": {"view": "metrics"}}
        response = handler(event, None)
    assert response["statusCode"] == 200
    return json.loads(response["body"])["metrics"]


def test_legacy_only_page_is_read_by_a_legacy_consumer() -> None:
    for item in _listed(_page()[:1]):
        _LegacyMetric.model_validate(item)


@pytest.mark.parametrize("query", [None, {"view": "metrics"}], ids=["default", "metrics"])
def test_mixed_page_is_read_by_a_legacy_consumer(query: dict[str, str] | None) -> None:
    """Both kinds written through the one writer: the page's ``metrics`` holds the raw SQL one, which the strict client
    reads, on the default route and on ``view=metrics``."""
    with h2.built("legacy-osi"), h2._caller(None):
        writer = MetricWriter(h2.NS)
        for metric in _page():
            writer.create(MetricDefinition(**{**vars(metric), "data_source_id": "ds-1"}), "author@example.com")
        listed = h2._send("GET", h2.METRICS, query=query)
        modelled = h2._send("GET", h2.METRICS, query={"view": "models"})
    assert listed["status"] == 200, listed
    names = {item["name"] for item in listed["body"]["metrics"]}
    assert "monthly_revenue" in names and "bought_category" not in names
    for item in listed["body"]["metrics"]:
        _LegacyMetric.model_validate(item)
    assert "bought_category" in {m["name"] for m in modelled["body"]["models"]}
