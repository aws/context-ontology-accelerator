# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A threshold Graph Tier 1 cannot send as a JSON number declines; it never reaches the route as infinity.

A segment whose threshold has no maximum accepts any written number, and float() of a 400-digit number is inf,
which the HTTP client refuses to encode (a 500). The binder declines it instead.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from coa_serve.tier1.graph.binder import BoundCall, GraphDecline, bind
from coa_serve.tier1.graph.labels import LabelIndex

from .test_graph_tier1_binder import CATALOG, ROWS

pytestmark = pytest.mark.unit

_UNBOUNDED = replace(
    CATALOG,
    segments=tuple(
        replace(s, threshold_parameter=replace(s.threshold_parameter, maximum=None)) for s in CATALOG.segments
    ),
)
_INDEX = LabelIndex.from_rows(_UNBOUNDED.segments, ROWS)


def test_a_threshold_too_large_for_a_float_declines() -> None:
    result = bind(f"How many households have a YouTube app affinity above {'9' * 400}?", _UNBOUNDED, _INDEX)
    assert isinstance(result, GraphDecline), result
    assert "threshold" in result.reason


def test_a_large_finite_threshold_is_still_sent() -> None:
    result = bind("How many households have a YouTube app affinity above 1000000?", _UNBOUNDED, _INDEX)
    assert isinstance(result, BoundCall), result
    json.dumps(result.call, allow_nan=False)
