# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One request-level order on every layer: the request shape, the metric and entity, the
segments, and only then the filters (oss all filters).

So adding an undeclared filter to a request never changes the refusal the request already gets for its shape, its
metric, its entity or its segments; the filter's undeclared_filter shows only on a request that is otherwise fine.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from .test_evaluate_metrics_graph import SOCCER_MOMS_INTO_JAZZ, declare_member
from .test_evaluate_metrics_operators_and_numbers import _governed
from .test_evaluate_metrics_segment_logic import _graph, _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

UNDECLARED = {"dimension": "orders.nosuch", "operator": "equals", "values": ["x"]}
SEGMENT = [{"segment": "credit_at_least", "params": {"floor": 5}}]
C = {"entity": "customer"}
REFUSED_BEFORE_FILTERS = {
    "unknown-metric": ({**C, "segments": SEGMENT, "metrics": ["nosuch"]}, "unknown_metric"),
    "segment-as-metric": ({**C, "segments": SEGMENT, "metrics": ["credit_at_least"]}, "wrong_kind"),
    "two-metrics": ({**C, "segments": SEGMENT, "metrics": ["revenue", "revenue"]}, "unsupported_composition"),
    "two-group-by": (
        {**C, "segments": SEGMENT, "metrics": ["revenue"], "groupBy": [{"field": "a.b"}, {"field": "c.d"}]},
        "unsupported_feature",
    ),
    "unknown-entity": ({"entity": "nobody", "segments": SEGMENT, "metrics": ["revenue"]}, "incompatible_member"),
    "unknown-segment": ({**C, "segments": [{"segment": "zz"}], "metrics": ["revenue"]}, "unknown_metric"),
    "metric-as-segment": ({**C, "segments": [{"segment": "revenue"}], "metrics": ["revenue"]}, "wrong_kind"),
    "parameter-missing": (
        {**C, "segments": [{"segment": "credit_at_least"}], "metrics": ["revenue"]},
        "unbound_parameter",
    ),
    "parameter-type": (
        {**C, "segments": [{"segment": "credit_at_least", "params": {"floor": "high"}}], "metrics": ["revenue"]},
        "invalid_type",
    ),
    "unknown-preset": (
        {**C, "segments": [{"segment": "credit_at_least", "preset": "nope"}], "metrics": ["revenue"]},
        "unknown_preset",
    ),
    "count-unknown-segment": ({**C, "read": "count", "segments": [{"segment": "zz"}]}, "unknown_metric"),
    "members-unknown-segment": (
        {**C, "read": "members", "maxMembers": 5, "segments": [{"segment": "zz"}]},
        "unknown_metric",
    ),
    "members-without-a-bound": ({**C, "read": "members", "segments": SEGMENT}, "undeclared_field"),
    # a segment-free read's shape refusal is no filter-only cohort refusal
    "segment-free-two-metrics": ({**C, "metrics": ["revenue", "revenue"]}, "unsupported_composition"),
    "segment-free-two-metrics-unknown-entity": (
        {"entity": "nobody", "metrics": ["revenue", "revenue"]},
        "unsupported_composition",
    ),
}


def _code(body: dict[str, Any]) -> str:
    _, answer, executor, seen = _sql(body)
    assert answer["answerExecutions"] == 0 and executor.calls == [] and seen == [], answer
    return str(answer.get("code"))


@pytest.mark.parametrize(("body", "code"), REFUSED_BEFORE_FILTERS.values(), ids=REFUSED_BEFORE_FILTERS)
def test_an_undeclared_filter_never_changes_an_earlier_refusal(body: dict[str, Any], code: str) -> None:
    _governed()
    assert _code(body) == code
    assert _code({**body, "filters": [UNDECLARED]}) == code


@pytest.mark.parametrize(
    "body", [{**C, "metrics": ["revenue"]}, {**C, "read": "count"}, {**C, "segments": SEGMENT, "metrics": ["revenue"]}]
)
def test_the_filter_is_refused_on_a_request_that_is_otherwise_fine(body: dict[str, Any]) -> None:
    """A segment-free read with an undeclared filter is undeclared_filter, as is a fine segmented read."""
    _governed()
    assert _code({**body, "filters": [UNDECLARED]}) == "undeclared_filter"


@pytest.mark.parametrize(
    "change",
    [{"entity": "nobody"}, {"segments": [{"segment": "zz"}]}],
    ids=["unknown-entity", "unknown-segment"],
)
def test_the_graph_route_checks_the_entity_and_segments_before_the_filters(
    change: dict[str, Any], tmp_path: Path
) -> None:
    declare_member()
    body = {**SOCCER_MOMS_INTO_JAZZ, **change}
    without, _ = _graph(tmp_path, body)
    with_filter, runtime = _graph(tmp_path, {**body, "filters": [{**UNDECLARED, "dimension": "members.nosuch"}]})
    assert without["status"] == "refused" and with_filter.get("code") == without.get("code"), (without, with_filter)
    assert with_filter["answerExecutions"] == 0 and runtime.requests == []
