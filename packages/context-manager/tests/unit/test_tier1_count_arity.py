# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On the served structured call, a member count takes 1 to max_segments segments.

``read: count`` and ``metrics: [member_count]`` are one read. With no segment it would
count every member of the entity, so it refuses ``unsupported_composition`` before execution, as
the graph does. Other metric reads keep 0 to max_segments segments (8 by default).
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.metric_evaluate import evaluate_metrics
from coa_serve.tier1.metric_types import ComposeRefusal, MetricRead, RefusalReason

from .test_metric_read_sql import CATALOG, JAZZ

pytestmark = pytest.mark.unit

_SEG = {"segment": "interested_in", "params": {"topic": JAZZ}}
_REGION = [{"field": "customers.region"}]

_ZERO_SEGMENT_COUNTS = {
    "read_count_empty": {"entity": "customer", "segments": [], "read": "count"},
    "read_count_absent": {"entity": "customer", "read": "count"},
    "member_count_empty": {"entity": "customer", "segments": [], "metrics": ["member_count"]},
    "member_count_absent": {"entity": "customer", "metrics": ["member_count"]},
    "member_count_grouped": {"entity": "customer", "segments": [], "metrics": ["member_count"], "groupBy": _REGION},
}


async def _never(sql: str) -> list[dict[str, object]]:
    raise AssertionError(f"executed: {sql}")


@pytest.mark.parametrize("request_", _ZERO_SEGMENT_COUNTS.values(), ids=_ZERO_SEGMENT_COUNTS.keys())
def test_a_member_count_without_a_segment_is_refused_at_binding(request_) -> None:
    bound = bind_metric_request(request_, CATALOG)
    assert isinstance(bound, ComposeRefusal), bound
    assert bound.reason is RefusalReason.UNSUPPORTED_COMPOSITION


@pytest.mark.asyncio
@pytest.mark.parametrize("request_", _ZERO_SEGMENT_COUNTS.values(), ids=_ZERO_SEGMENT_COUNTS.keys())
async def test_a_member_count_without_a_segment_has_zero_executions(request_) -> None:
    result = await evaluate_metrics(request_, CATALOG, _never, guard=lambda _sql: None)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.UNSUPPORTED_COMPOSITION
    assert result.answer_executions == 0 and result.sql is None


@pytest.mark.parametrize("segments", [[_SEG], [_SEG, _SEG]], ids=["one", "two"])
@pytest.mark.parametrize("form", [{"read": "count"}, {"metrics": ["member_count"]}], ids=["read_count", "member_count"])
def test_a_member_count_with_one_or_two_segments_binds(segments, form) -> None:
    assert isinstance(bind_metric_request({"entity": "customer", "segments": segments, **form}, CATALOG), MetricRead)


@pytest.mark.parametrize("form", [{"read": "count"}, {"metrics": ["member_count"]}], ids=["read_count", "member_count"])
def test_a_member_count_beyond_the_segment_ceiling_stays_refused(form) -> None:
    # The ceiling is the catalog's max_segments, 8 by default; 3 segments now bind.
    assert isinstance(bind_metric_request({"entity": "customer", "segments": [_SEG] * 3, **form}, CATALOG), MetricRead)
    bound = bind_metric_request({"entity": "customer", "segments": [_SEG] * 9, **form}, CATALOG)
    assert isinstance(bound, ComposeRefusal) and bound.reason is RefusalReason.UNSUPPORTED_COMPOSITION


@pytest.mark.parametrize("group_by", [None, _REGION], ids=["ungrouped", "grouped"])
def test_a_measure_read_without_a_segment_still_binds(group_by) -> None:
    request = {"entity": "customer", "segments": [], "metrics": ["sum_amount"]}
    bound = bind_metric_request(request | ({"groupBy": group_by} if group_by else {}), CATALOG)
    assert isinstance(bound, MetricRead) and bound.segments == ()
