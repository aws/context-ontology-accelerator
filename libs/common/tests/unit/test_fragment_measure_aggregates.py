# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A fragment measure names any one-column, exact, scalar table aggregate; an unserved one is always refused."""

from __future__ import annotations

import pytest
from coa_common.fragment_contract import FragmentSpec, MetricMeasure, located_refusals

pytestmark = pytest.mark.unit


def _body(agg: str, **measure: object) -> dict[str, object]:
    return {"memberKey": "m.id", "parameters": [], "measures": [{"name": "spread", "agg": agg, **measure}]}


def test_a_written_stddev_samp_measure_is_refused_as_not_served_yet() -> None:
    refusals = located_refusals(_body("STDDEV_SAMP", column="m.score"))
    assert [(r.path, r.rule, r.message) for r in refusals] == [
        ("/fragment/measures/0/agg", "fragment.measure.served", "STDDEV_SAMP is not served yet")
    ]


def test_a_stored_stddev_samp_measure_is_refused_when_loaded() -> None:
    spec = FragmentSpec(member_key="m.id", measures=[MetricMeasure("spread", "stddev_samp", column="m.score")])
    with pytest.raises(ValueError, match="STDDEV_SAMP is not served yet"):
        FragmentSpec.from_dict(spec.to_dict())


@pytest.mark.parametrize("agg", ["COUNT", "SUM", "AVG", "MIN", "MAX"])
def test_the_served_aggregations_are_written_as_before(agg: str) -> None:
    assert located_refusals(_body(agg, column="m.score")) == []


def test_a_table_aggregation_without_a_column_is_refused_for_the_column() -> None:
    assert "fragment.measure.column" in {r.rule for r in located_refusals(_body("COUNT_IF"))}
