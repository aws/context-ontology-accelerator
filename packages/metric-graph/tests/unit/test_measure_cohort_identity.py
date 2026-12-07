# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Cohort member counts check member identity like the 2-condition AND count.

A segment whose memberKey differs (other_member, ?person) refuses composition/incompatible_member on every cohort read:
OR counts and 3+ AND counts as well as members reads, before any execution (the probe_identity.py).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import AFFINITY, ID, interest, write_fixture

from coa_metric_graph import measure_runtime

SOCCER = interest(ID + "soccer")
BUYERS = {"segment": "buyers"}
OTHER = {"queryBackend": "SPARQL", "dataSourceId": "fm", "memberKey": "?person", "name": "other_member",
         "body": f"?person <{AFFINITY}> ?x .", "parameters": {}}  # fmt: skip


@pytest.mark.parametrize(
    ("segments", "logic"),
    [([SOCCER, {"segment": "other_member"}], "OR"), ([SOCCER, BUYERS, {"segment": "other_member"}], "AND"),
     ([SOCCER, {"segment": "other_member"}], "AND")],
)  # fmt: skip
@pytest.mark.parametrize("read", ["member_count", "members"])
def test_mixed_member_identities_refuse_on_every_cohort_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, segments: list[dict[str, object]], logic: str, read: str
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_rows", lambda *args: calls.append(args))
    request: dict[str, object] = {"segments": segments, "segmentLogic": logic}
    request.update({"read": "members", "maxMembers": 10} if read == "members" else {"metrics": [read]})
    result = measure_runtime.execute_measure(*write_fixture(tmp_path, extra_segments=(OTHER,)), request)
    assert (result["status"], result["stage"], result["code"], calls) == (
        "refused", "composition", "incompatible_member", [])  # fmt: skip


@pytest.mark.parametrize("logic", ["AND", "OR"])
@pytest.mark.parametrize(
    "read",
    [{"metrics": ["sum_amount"]}, {"metrics": ["avg_amount"]}, {"metrics": ["order_count"]},
     {"metrics": ["sum_amount"], "groupBy": [{"field": "region"}]}],
    ids=["sum", "avg", "count-facts", "grouped-sum"],
)  # fmt: skip
def test_mixed_member_identities_refuse_on_every_measure_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logic: str, read: dict[str, object]
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    monkeypatch.setattr(measure_runtime, "deadline_rows", lambda *args: calls.append(args))
    request = {"segments": [SOCCER, {"segment": "other_member"}], "segmentLogic": logic, **read}
    result = measure_runtime.execute_measure(*write_fixture(tmp_path, extra_segments=(OTHER,)), request)
    assert (result["status"], result.get("stage"), result.get("code"), calls) == (
        "refused", "composition", "incompatible_member", [])  # fmt: skip
