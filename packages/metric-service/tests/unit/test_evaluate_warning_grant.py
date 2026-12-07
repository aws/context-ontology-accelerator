# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shadow warnings obey the metric-store name grant while governed answers stay unchanged.

The SQL demo's governed answers, beside a metric-store metric, are the counts its ``data.json`` holds.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricNeptuneClient

from . import h2_recorder as h2
from .test_affinity_sql_demo import FLOW
from .test_graph_metric_segment_filter import UNFILTERED, _with_filtered_metric
from .test_legacy_shadow_rule import _seed_metric_store

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]


@pytest.mark.parametrize("allowed_kind", ["id_only", "name", "unrestricted"])
def test_shadow_warning_requires_the_metric_store_name_grant(allowed_kind: str) -> None:
    call = {"entity": "household", "metrics": [UNFILTERED]}
    with h2.built("graph-aggregates"), h2._caller(None):
        _with_filtered_metric()
        catalog = Catalog(store=NeptuneEnvelopeStore([h2.NS]), require_segment_semantics=False)
        (metric,) = [m for m in catalog.metrics(h2.NS) if m.name == UNFILTERED]
        assert metric.metric_id != metric.name
        before = h2._send("POST", h2.EVALUATE, call)
        _seed_metric_store(UNFILTERED, "An older metric with the same name")
        allowed = {"id_only": [metric.metric_id], "name": [metric.name], "unrestricted": None}[allowed_kind]
        with (
            h2._caller(allowed),
            patch.object(
                MetricNeptuneClient, "has_metric", autospec=True, side_effect=MetricNeptuneClient.has_metric
            ) as lookup,
        ):
            after = h2._send("POST", h2.EVALUATE, call)
        named_reads = [c for c in lookup.call_args_list if c.args[1:] == (h2.NS, UNFILTERED)]
    assert before["status"] == after["status"] == 200
    assert before["body"]["status"] == after["body"]["status"] == "ok", (before, after)
    assert {k: v for k, v in after["body"].items() if k != "warnings"} == before["body"]
    if allowed_kind == "id_only":
        assert not named_reads, "A governed ID grant must not look up the denied metric-store copy"
        assert "warnings" not in after["body"], after
    else:
        assert len(named_reads) == 1
        assert after["body"]["warnings"] == [
            {
                "code": "shadowed_metric",
                "metric": UNFILTERED,
                "message": f"the metric store also holds a metric named '{UNFILTERED}'; GetMetric shows that copy",
            }
        ]


def test_the_sql_demo_answers_are_what_the_data_says() -> None:
    with h2.built("sql-demo-mixed"):
        for name, (call, expected) in FLOW.items():
            body = {"entity": "household", "metrics": ["member_count"], **call}
            answer = h2._send("POST", h2.EVALUATE, body, engine=h2._engine("sql-demo-mixed"))
            assert (answer["body"]["status"], answer["body"]["value"]) == ("ok", expected), name
