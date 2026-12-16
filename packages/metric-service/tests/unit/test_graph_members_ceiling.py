# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A registered graph source returns at most METRIC_GRAPH_MAX_MEMBERS members, one under the executor's row cap."""

from __future__ import annotations

import pytest
from coa_metrics.api import graph_source

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("members", "row_cap", "expected"),
    [(None, None, 10_000), ("500", None, 500), ("50000", None, 10_000), ("50000", "60000", 50_000),
     ("0", None, 10_000), ("lots", None, 10_000), (None, "2", 1)],
)  # fmt: skip
def test_the_members_ceiling_reads_its_setting_below_the_row_cap(
    monkeypatch: pytest.MonkeyPatch, members: str | None, row_cap: str | None, expected: int
) -> None:
    for name, value in (("METRIC_GRAPH_MAX_MEMBERS", members), ("COA_GRAPH_ROW_CAP", row_cap)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert graph_source.registered_max_rows() == expected


def test_an_unreadable_row_cap_makes_the_graph_seam_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COA_GRAPH_ROW_CAP", "many")
    with pytest.raises(graph_source.GraphRouteUnavailable):
        graph_source.registered_max_rows()


def test_a_row_cap_below_two_makes_the_graph_seam_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COA_GRAPH_ROW_CAP", "1")
    with pytest.raises(graph_source.GraphRouteUnavailable):
        graph_source.registered_max_rows()
