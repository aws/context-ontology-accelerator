# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Structured-call refusals for filters, time ranges and measures happen before any answer execution:
the measure runtime's one submission point is never reached."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_measure_time import APRIL, BUYERS, fixture

from coa_metric_graph import measure_runtime

TS = "orders.order_ts"


@pytest.mark.parametrize(
    ("request_", "code"),
    [
        ({"filters": [{"field": "nosuch", "op": "EQ", "value": "x"}]}, "undeclared_filter"),
        ({"filters": [{"field": "product", "op": "GT", "value": "x"}]}, "unsupported_feature"),
        ({"timeRange": {"start": "2026-05-01", "end": "2026-04-01"}}, "invalid_time_range"),
        ({"timeRange": {"period": "last_quarter", "reference": "2026-07-15T12:00:00+01:00", "calendar": "fiscal"}},
         "undeclared_calendar"),
        ({"metrics": ["sum_amount"], "timeRange": APRIL}, "time_not_queryable"),
        ({"groupBy": [{"field": TS, "grain": "DAY"}]}, "grain_mismatch"),
        ({"groupBy": [{"field": "region", "grain": "MONTH"}]}, "grain_mismatch"),
        ({"metrics": ["sum_as_of"], "timeRange": APRIL}, "unsupported_feature"),
        ({"metrics": ["member_count"], "filters": [{"field": "product", "op": "EQ", "value": "https://e.test/p"}]},
         "unsupported_feature"),
        ({"groupBy": [{"field": "nosuch"}]}, "undeclared_dimension"),
    ],
)  # fmt: skip
def test_refusals_never_reach_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_: dict[str, object], code: str
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    monkeypatch.setattr(measure_runtime, "deadline_rows", lambda *args: calls.append(args))
    request = {"segments": [BUYERS], "metrics": ["sum_london"], **request_}
    result = measure_runtime.execute_measure(*fixture(tmp_path), request)
    assert (result["status"], result["code"], calls) == ("refused", code, [])


def test_control_a_served_read_reaches_the_engine_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    with pytest.raises(AttributeError):  # the stub returns no rows object
        measure_runtime.execute_measure(*fixture(tmp_path), {"segments": [BUYERS], "metrics": ["sum_london"]})
    assert len(calls) == 1
