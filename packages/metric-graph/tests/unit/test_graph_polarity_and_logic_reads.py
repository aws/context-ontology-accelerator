# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Graph reads take polarity and logic through the shared segment options, and refuse an unknown logic.

Polarity is read through the shared coa_common.segment_options, as on SQL: null is include, a non-string
(1, true, [], {}) is request_shape/invalid_type and never a crash, any other string not_in_enum. The cohort
compiler itself refuses a logic outside AND and OR (not_in_enum); "and" is never read as OR. The shared reading is
the only one (here: the local copy is gone; test_shared_options pins the shared reading). No "final_query_shape"
wording.
Fixture: buyers = C1, C2, C3; jazz = C1, C2; soccer = C1.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import ID, interest, write_fixture

from coa_metric_graph import measure_catalog, measure_cohort, measure_guard, measure_members
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.models import AdmissionError

BUYERS = {"segment": "buyers"}
SOCCER = interest(ID + "soccer")
READS = {"count": ({"metrics": ["member_count"]}, 1), "sum": ({"metrics": ["sum_amount"]}, "150.00"),
         "members": ({"read": "members", "maxMembers": 10}, ["C1"])}  # fmt: skip


def outcome(result: dict[str, object]) -> object:
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    if "members" in result:
        return [item["value"].rsplit("/", 1)[1] for item in result["members"]]  # type: ignore[union-attr]
    return result.get("value")


@pytest.mark.parametrize("read", sorted(READS))
def test_a_null_polarity_is_include(tmp_path: Path, read: str) -> None:
    extra, expected = READS[read]
    request = {"segments": [BUYERS, {**SOCCER, "polarity": None}], **extra}
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == expected


@pytest.mark.parametrize("value", [1, True, 0.5, [], {}, ["exclude"], {"polarity": "exclude"}])
@pytest.mark.parametrize("read", sorted(READS))
def test_a_non_string_polarity_is_invalid_type(tmp_path: Path, read: str, value: object) -> None:
    request = {"segments": [BUYERS, {**SOCCER, "polarity": value}], **READS[read][0]}
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == ("refused", "request_shape", "invalid_type")


@pytest.mark.parametrize("value", ["Exclude", "not", " exclude", "", "INCLUDE ", "eXCLUDE"])
def test_another_string_polarity_is_not_in_enum(tmp_path: Path, value: str) -> None:
    request = {"segments": [BUYERS, {**SOCCER, "polarity": value}], "metrics": ["member_count"]}
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == ("refused", "request_shape", "not_in_enum")


# the Smithy value only; EXCLUDE: test_graph_polarity_values_and_exclusion_flag
@pytest.mark.parametrize("value", ["exclude"])
def test_the_smithy_spelling_excludes(tmp_path: Path, value: str) -> None:
    request = {"segments": [BUYERS, {**SOCCER, "polarity": value}], "metrics": ["member_count"]}
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == 2  # C2, C3


@pytest.mark.parametrize("logic", ["and", "or", "xor", "", "AND ", None])
def test_the_cohort_compiler_refuses_an_unknown_logic(logic: object) -> None:
    for call in (lambda: measure_cohort.is_legacy(1, logic),  # type: ignore[arg-type]
                 lambda: measure_cohort.render_cohort((), None, "members", logic),  # type: ignore[arg-type]
                 lambda: measure_cohort.compile_cohort((), None, "count", logic)):  # type: ignore[arg-type]  # fmt: skip
        with pytest.raises(AdmissionError) as raised:
            call()
        assert (raised.value.payload.stage, raised.value.payload.code) == ("request_shape", "not_in_enum")


@pytest.mark.parametrize("segments", [[SOCCER], [interest(), SOCCER], [interest(), SOCCER, BUYERS]])
def test_a_members_read_past_admission_never_answers_and_as_or(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, segments: list[dict[str, object]]
) -> None:
    monkeypatch.setattr(measure_members, "segment_logic", lambda raw: raw["segmentLogic"])
    request = {"segments": segments, "segmentLogic": "and", "read": "members", "maxMembers": 10}
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == ("refused", "request_shape", "not_in_enum")


def test_the_local_copy_is_gone() -> None:
    for name in ("POLARITIES", "EXCLUSION_OFF", "flag_on", "shared_flag_on"):
        assert not hasattr(measure_catalog, name), name


def test_no_pending_decision_wording() -> None:
    assert "pending" not in (measure_guard.__doc__ or "")
    assert "PD-B1" not in Path(measure_guard.__file__).read_text()
