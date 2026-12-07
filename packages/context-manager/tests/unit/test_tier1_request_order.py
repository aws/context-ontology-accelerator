# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One request-level order on every layer, so a request's code never depends on the layer.

1. the request shape; 2. the metric and the entity (unknown_metric, wrong_kind, incompatible_member); 3. the
segments, their names and then their values; 4. the filters, by the check-order steps across all filters (the shared
validator). Filters depend on the entity's declared dimensions, so the entity is resolved first. A count with no
segment names its cohort only after its filters are read, so an undeclared filter is still undeclared_filter
.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.metric_types import ComposeRefusal

from .test_metric_read_sql import CATALOG, JAZZ

pytestmark = pytest.mark.unit

_NOSUCH = {"dimension": "customers.nosuch", "operator": "equals", "values": ["x"]}
_REGION = {"dimension": "customers.region", "operator": "equals", "values": ["West"]}
_JAZZ = {"segment": "interested_in", "params": {"topic": JAZZ}}
_TOO_HIGH = {"segment": "interested_in", "params": {"topic": JAZZ, "threshold": Decimal("5")}}


_ORDER = [
    # 2. the metric, then the entity, before the segments and the filters
    pytest.param(
        {"entity": "nosuch", "metrics": ["nosuch"], "segments": [_JAZZ]}, "unknown_metric", id="metric_before_entity"
    ),
    pytest.param(
        {"entity": "nosuch", "metrics": ["sum_amount"], "segments": [_JAZZ], "filters": [_NOSUCH]},
        "incompatible_member",
        id="entity_before_filters",
    ),
    pytest.param(
        {"entity": "nosuch", "metrics": ["sum_amount"], "segments": [{"segment": "zz"}]},
        "incompatible_member",
        id="entity_before_segments",
    ),
    pytest.param(
        {"entity": "nosuch", "read": "count", "filters": [_REGION]},
        "incompatible_member",
        id="entity_before_a_segment_free_cohort",
    ),
    # 3. the segments, names and values, before the filters
    pytest.param(
        {"metrics": ["sum_amount"], "segments": [{"segment": "zz"}], "filters": [_NOSUCH]},
        "unknown_metric",
        id="segment_name",
    ),
    pytest.param(
        {"metrics": ["sum_amount"], "segments": [_TOO_HIGH], "filters": [_NOSUCH]},
        "out_of_bounds",
        id="segment_value_before_filters",
    ),
    pytest.param({"metrics": ["nosuch"], "filters": [_NOSUCH]}, "unknown_metric", id="segment_free_metric_first"),
    # 4. the filters; a segment-free count's cohort rule comes after them
    pytest.param({"read": "count", "filters": [_NOSUCH]}, "undeclared_filter", id="segment_free_undeclared_filter"),
    pytest.param({"read": "count"}, "unsupported_composition", id="segment_free_no_filter"),
]


@pytest.mark.parametrize(("request_", "code"), _ORDER)
def test_the_request_level_order(request_: dict, code: str) -> None:
    refused = bind_metric_request({"entity": "customer", **request_}, CATALOG)
    assert isinstance(refused, ComposeRefusal) and str(refused.reason) == code, refused
