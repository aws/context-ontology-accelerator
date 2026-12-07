# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Segment logic and the exclusion flag, read one way, on graph.

Ruling 1: segmentLogic absent or null means AND; a non-string value is request_shape/invalid_type; any string but "AND"
or "OR" (case-sensitive) is not_in_enum, on measure reads, member counts and members reads. Ruling 2: the exclusion flag
follows the shared parser (coa_common.flags.flag_on): unset or blank means on; off, false, 0 and no, trimmed and in any
case, mean off. Fixture: jazz = C1, C2; soccer = C1; buyers = C1, C2, C3; C1 sums 150.00.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import ID, interest, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

THREE = [interest(), interest(ID + "soccer"), {"segment": "buyers"}]  # AND: C1
READS = {"sum": ({"metrics": ["sum_amount"]}, "150.00"), "count": ({"metrics": ["member_count"]}, 1),
         "members": ({"read": "members", "maxMembers": 10}, [ID + "C1"])}  # fmt: skip


def outcome(result: dict[str, object]) -> object:
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    if "members" in result:
        return [item["value"] for item in result["members"]]  # type: ignore[union-attr]
    return result.get("value")


@pytest.mark.parametrize("read", sorted(READS))
def test_a_null_segment_logic_means_and(tmp_path: Path, read: str) -> None:
    extra, expected = READS[read]
    request = {"segments": THREE, "segmentLogic": None, **extra}
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == expected


@pytest.mark.parametrize("value", [1, True, 0.5, ["AND"], {"logic": "AND"}])
@pytest.mark.parametrize("read", sorted(READS))
def test_a_non_string_segment_logic_is_invalid_type(tmp_path: Path, read: str, value: object) -> None:
    request = {"segments": THREE, "segmentLogic": value, **READS[read][0]}
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == ("refused", "request_shape", "invalid_type")


@pytest.mark.parametrize("value", ["and", "Or", "XOR", "", " AND"])
@pytest.mark.parametrize("read", sorted(READS))
def test_another_string_segment_logic_is_not_in_enum(tmp_path: Path, read: str, value: str) -> None:
    request = {"segments": THREE, "segmentLogic": value, **READS[read][0]}
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == ("refused", "request_shape", "not_in_enum")


@pytest.mark.parametrize("flag", ["", "   ", "\n"])
def test_a_blank_exclusion_flag_means_the_default_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", flag)
    request = {"segments": [{"segment": "buyers"}, {**interest(ID + "soccer"), "polarity": "exclude"}],
               "metrics": ["member_count"]}  # fmt: skip
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == 2  # C2, C3
