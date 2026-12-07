# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""As-of metrics on graph, with the SQL semantics: one statement grouped by the snapshot date, newest first,
LIMIT 1, so a range is answered at its single as-of point (the latest snapshot date before the range end) and never
by summing snapshots across dates. SNAPSHOTS dates O1 2026-04-30 (100.00), O2 and O3 2026-06-30 (50.00, 30.00) and
O4 2026-08-31 (20.00)."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import MEASURES
from test_measure_time import BUYERS, Q2, fixture, outcome

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

AS_OF = {"timeDimension": "orders.order_date", "timezone": "UTC", "timeSemantics": "AS_OF"}


def as_of_fixture(tmp_path: Path, variant: str = "SNAPSHOTS") -> tuple[Path, Path, Path]:
    sum_amount = MEASURES["measures"]["sum_amount"]  # type: ignore[index]
    return fixture(tmp_path, variant=variant, sum_snapshot={**sum_amount, **AS_OF},
                   sum_snapshot_ts={**sum_amount, **AS_OF, "timeDimension": "orders.order_ts"})  # fmt: skip


def read(time_range: object | None = None, metric: str = "sum_snapshot", **extra: object) -> dict[str, object]:
    request: dict[str, object] = {"segments": [BUYERS], "metrics": [metric], **extra}
    if time_range is not None:
        request["timeRange"] = time_range
    return request


@pytest.mark.parametrize(
    ("time_range", "expected", "as_of"),
    [
        (Q2, "80.00", "2026-06-30"),  # O2 + O3 at 30 June; never 180.00 (every snapshot in range)
        ({"start": "2026-04-01", "end": "2026-06-01"}, "100.00", "2026-04-30"),
        ({"start": "2026-09-01", "end": "2026-10-01"}, "20.00", "2026-08-31"),  # the start does not bound it
        ({"start": "2026-01-01", "end": "2026-02-01"}, None, None),
        (None, "20.00", "2026-08-31"),  # no range: the latest snapshot
    ],
)
def test_an_as_of_metric_answers_at_one_as_of_point(
    tmp_path: Path, time_range: object, expected: object, as_of: str | None
) -> None:
    result = execute_measure(*as_of_fixture(tmp_path), read(time_range))
    assert (outcome(result), result.get("as_of")) == (expected, as_of)


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        (read(Q2, groupBy=[{"field": "orders.order_date", "grain": "DAY"}]),
         ("refused", "query_semantics", "grain_mismatch", None)),
        (read(Q2, groupBy=[{"field": "region"}]), ("refused", "query_semantics", "unsupported_feature", None)),
        (read(Q2, metric="sum_snapshot_ts"), ("refused", "query_semantics", "unsupported_feature", None)),
    ],
)  # fmt: skip
def test_unservable_as_of_reads_refuse(tmp_path: Path, request_: dict[str, object], expected: object) -> None:
    assert outcome(execute_measure(*as_of_fixture(tmp_path), request_)) == expected


def test_the_guard_binds_the_as_of_shape(tmp_path: Path) -> None:
    compiled = compile_measure(*as_of_fixture(tmp_path), read(Q2))
    spec, source, query = compiled.spec, compiled.source, compiled.query  # type: ignore[union-attr]
    guard_measure_query(query, spec, source)
    for text in (query.replace("DESC(?asOf)", "ASC(?asOf)"), query.replace("LIMIT 1", "LIMIT 2"),
                 query.replace('"2026-07-01"', '"2026-09-01"')):  # fmt: skip
        assert text != query
        with pytest.raises(AdmissionError):
            guard_measure_query(text, spec, source)
