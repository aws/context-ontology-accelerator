# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Members reads at the measure front door: {segments, read: "members", maxMembers}.

Unserved members (polarity, groupBy, timeRange, filters, metrics) refuse request_shape/unsupported_feature before
compilation; maxMembers is required and range-checked against the source's
max_rows (a bound above it is refused out_of_bounds); a non-IRI member wins over the bound; members carry their
identity kind.
The members/count compiler itself is unchanged.
"""

from __future__ import annotations

import multiprocessing
from pathlib import Path

import pytest
from measure_support import ID, interest, write_fixture

from coa_metric_graph import measure_runtime
from coa_metric_graph.measure_models import MeasureRows
from coa_metric_graph.measure_operation import real_measure_operation

JAZZ = interest()
UNSERVED = ("refused", "request_shape", "unsupported_feature")


def read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **members: object) -> tuple[dict[str, object], int]:
    calls = multiprocessing.get_context("fork").Value("i", 0)

    def counted(dataset: str, query: str) -> MeasureRows:
        with calls.get_lock():
            calls.value += 1
        return real_measure_operation(dataset, query)

    monkeypatch.setattr(measure_runtime, "real_measure_operation", counted)  # the class's members read
    request = {"segments": [JAZZ], "read": "members", "maxMembers": 10, **members}
    return measure_runtime.execute_measure(*write_fixture(tmp_path), request), calls.value


def outcome(result: dict[str, object]) -> tuple[object, ...]:
    return (result["status"], result.get("stage"), result.get("code"))


@pytest.mark.parametrize(
    "members",
    [
        {"segments": [{**JAZZ, "polarity": "exclude"}]},
        {"groupBy": [{"field": "region"}]},
        {"timeRange": {"start": "2026-04-01", "end": "2026-05-01"}},
        {"metrics": ["sum_amount"]},
        {"read": "count"},
    ],
)
def test_unserved_members_of_a_members_read_refuse_before_compilation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, members: dict[str, object]
) -> None:
    result, executions = read(tmp_path, monkeypatch, **members)
    assert (outcome(result), executions) == (UNSERVED, 0)


@pytest.mark.parametrize(
    ("bound", "code"),
    [(None, "undeclared_field"), (True, "invalid_type"), (1.5, "invalid_type"), ("10", "invalid_type"),
     (0, "out_of_bounds")],
)  # fmt: skip
def test_max_members_is_a_required_positive_integer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound: object, code: str
) -> None:
    members = {"maxMembers": bound} if bound is not None else {}
    request = {"segments": [JAZZ], "read": "members", **members}
    monkeypatch.setattr(measure_runtime, "real_query_operation", lambda *args: pytest.fail("submitted"))
    result = measure_runtime.execute_measure(*write_fixture(tmp_path), request)
    assert outcome(result) == ("refused", "request_shape", code)


@pytest.mark.parametrize("bound", [2, 100])  # jazz: C1 (i1, i2) and C2 (i3); 100 is the fixture's max_rows
def test_a_members_read_returns_typed_member_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound: int
) -> None:
    result, executions = read(tmp_path, monkeypatch, maxMembers=bound)
    expected = [{"kind": "RDF_IRI", "value": ID + name} for name in ("C1", "C2")]
    assert (result["status"], result["read"], result["members"], executions) == ("ok", "members", expected, 1)


def test_more_members_than_max_members_are_refused_row_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result, executions = read(tmp_path, monkeypatch, maxMembers=1)
    assert (result["status"], result["code"], executions) == ("refused", "row_limit", 1)
    assert "members" not in result


def test_a_complete_members_read_is_not_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result, _ = read(tmp_path, monkeypatch, maxMembers=2)
    assert "partial" not in result


def test_max_members_above_max_rows_is_refused_out_of_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result, executions = read(tmp_path, monkeypatch, maxMembers=101)  # the fixture's max_rows is 100
    assert (outcome(result), executions) == (("refused", "request_shape", "out_of_bounds"), 0)
    assert "members" not in result


def test_a_non_iri_member_wins_over_max_members(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def with_blank(dataset: str, query: str) -> MeasureRows:
        rows = real_measure_operation(dataset, query)
        blank = rows.rows[0][0].model_copy(update={"kind": "blank", "value": "b0"})
        return rows.model_copy(update={"rows": ((blank, *rows.rows[0][1:]), *rows.rows)})

    monkeypatch.setattr(measure_runtime, "real_measure_operation", with_blank)
    result = measure_runtime.execute_measure(
        *write_fixture(tmp_path), {"segments": [JAZZ], "read": "members", "maxMembers": 1}
    )
    assert outcome(result) == ("refused", "execution", "invalid_member")
