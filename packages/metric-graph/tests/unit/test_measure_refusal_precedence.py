# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Refusal precedence with two faults follows SQL: the grouping dimension is checked,
including its fan-out, before query filters and the time range (measure_sql: _dimension before _where)."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_measure_time import REGION, fixture, outcome

from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}
BAD_FILTER = [{"field": "nosuch", "op": "EQ", "value": "x"}]
BAD_RANGE = {"start": "2026-05-01", "end": "2026-04-01"}


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"filters": BAD_FILTER}, ("refused", "query_semantics", "undeclared_filter", None)),  # the validator's step 5
        ({"timeRange": BAD_RANGE}, ("refused", "composition", "fan_out_refused", None)),
    ],
)
def test_a_fan_out_dimension_refuses_before_a_bad_range_after_a_bad_filter(
    tmp_path: Path, extra: dict[str, object], expected: tuple[object, ...]
) -> None:
    """The dimension's fan-out is an engine check: it follows the shared request validator, so a bad
    filter wins, and precedes the range check."""
    metrics, sources, catalog = fixture(tmp_path)
    policy_text = sources.read_text()
    region = f'"{REGION}": {{"functional": true, "datatypes": ["http://www.w3.org/2001/XMLSchema#string"]}}'
    assert region in policy_text
    sources.write_text(policy_text.replace(region, f'"{REGION}": {{}}'))
    request = {"segments": [BUYERS], "metrics": ["sum_london"], "groupBy": [{"field": "region"}], **extra}
    assert outcome(execute_measure(metrics, sources, catalog, request)) == expected
