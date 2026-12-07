# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Polarity values, the exclusion flag and logic refusals on graph reads, and UTC-stored local values.

Polarity takes exactly the Smithy values include and exclude, case-sensitively; INCLUDE and EXCLUDE are
not_in_enum. With the exclusion flag off only an excluded segment refuses (unsupported_feature); include and null
are answered, as tier1. A logic outside AND and OR past admission is a typed not_in_enum on count and sum reads,
never a pydantic ValidationError. The package declares coa-common. A localValues field whose stored
timezone is UTC holds UTC instants, so Neptune's read-back form ("...T00:30:00.000Z") is the same value: its ranges
answer on a datetime_storage "utc" source and with Z-form values, as with offset-less ones; London still refuses.
Fixtures: buyers = C1, C2, C3; soccer = C1; C1 sums 150.00. Local times: O1 2026-04-01T00:30, O2 2026-04-15T12:00.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
from measure_support import ID, interest, write_fixture
from test_measure_time import APRIL, fixture, read

from coa_metric_graph import measure_catalog, measure_runtime
from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}
SOCCER = interest(ID + "soccer")
READS = {"count": ({"metrics": ["member_count"]}, 1), "sum": ({"metrics": ["sum_amount"]}, "150.00"),
         "members": ({"read": "members", "maxMembers": 10}, ["C1"])}  # fmt: skip
UNSERVED = ("refused", "request_shape", "unsupported_feature")
NOT_IN_ENUM = ("refused", "request_shape", "not_in_enum")
PROTOTYPE = Path(__file__).resolve().parents[2]


def outcome(result: dict[str, object]) -> object:
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    if "members" in result:
        return [item["value"].rsplit("/", 1)[1] for item in result["members"]]  # type: ignore[union-attr]
    return result.get("value")


def run(tmp_path: Path, polarity: object, read: str = "count") -> object:
    request = {"segments": [BUYERS, {**SOCCER, "polarity": polarity}], **READS[read][0]}
    return outcome(execute_measure(*write_fixture(tmp_path), request))


@pytest.mark.parametrize("value", ["INCLUDE", "EXCLUDE", "Include", "eXclude"])
def test_only_the_smithy_spelling_is_read(tmp_path: Path, value: str) -> None:
    assert run(tmp_path, value) == NOT_IN_ENUM


@pytest.mark.parametrize(("value", "expected"), [("include", 1), ("exclude", 2)])
def test_the_smithy_values_answer(tmp_path: Path, value: str, expected: int) -> None:
    assert run(tmp_path, value) == expected


@pytest.mark.parametrize("value", ["include", None])
@pytest.mark.parametrize("read", sorted(READS))
def test_an_included_segment_is_answered_with_the_flag_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: object, read: str
) -> None:
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", "off")
    assert run(tmp_path, value, read) == READS[read][1]


@pytest.mark.parametrize("read", sorted(READS))
def test_only_an_excluded_segment_refuses_with_the_flag_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", "off")
    assert run(tmp_path, "exclude", read) == UNSERVED


@pytest.mark.parametrize("logic", ["and", "xor", "", None, 1])
@pytest.mark.parametrize("read", ["count", "sum"])
def test_an_unknown_logic_past_admission_is_a_typed_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logic: object, read: str
) -> None:
    monkeypatch.setattr(measure_catalog, "segment_logic", lambda raw: logic)
    request = {"segments": [interest(), SOCCER], "segmentLogic": "AND", **READS[read][0]}
    assert outcome(execute_measure(*write_fixture(tmp_path), request)) == NOT_IN_ENUM


def test_the_package_declares_coa_common() -> None:
    project = tomllib.loads((PROTOTYPE / "pyproject.toml").read_text())
    assert "coa-common" in [re.split(r"[<>=!~ ;\[]", item)[0] for item in project["project"]["dependencies"]]
    assert project["tool"]["uv"]["sources"]["coa-common"] == {"workspace": True}  # resolved from the root uv.lock


def neptune_shaped(paths: tuple[Path, Path, Path]) -> tuple[Path, Path, Path]:
    """Every offset-less orderLocalTs value as Neptune reads it back: the same digits, as a UTC instant."""
    trig = Path(json.loads(paths[1].read_text())["sources"]["fm"]["dataset_path"])
    text = re.sub(r'(orderLocalTs "[0-9T:-]+)"', r'\1.000Z"', trig.read_text())
    assert ".000Z" in text
    trig.write_text(text)
    return paths


def declared(paths: tuple[Path, Path, Path], storage: str) -> tuple[Path, Path, Path]:
    raw = json.loads(paths[1].read_text())
    raw["sources"]["fm"]["datetime_storage"] = storage
    paths[1].write_text(json.dumps(raw))
    return paths


@pytest.mark.parametrize(("storage", "shape"), [("utc", "neptune"), ("utc", "lexical"), ("lexical", "neptune")])
def test_n2_a_stored_utc_field_answers_on_every_storage(tmp_path: Path, storage: str, shape: str) -> None:
    paths = declared(fixture(tmp_path, "UTC"), storage)
    if shape == "neptune":
        neptune_shaped(paths)
    assert outcome(measure_runtime.execute_measure(*paths, read("sum_local", APRIL))) == "150.00"


def test_n2_a_london_field_still_refuses_on_a_utc_storage_source(tmp_path: Path) -> None:
    paths = neptune_shaped(declared(fixture(tmp_path, "Europe/London"), "utc"))
    result = measure_runtime.execute_measure(*paths, read("sum_local", APRIL))
    assert outcome(result) == ("refused", "query_semantics", "time_not_queryable")


def test_n2_a_utc_field_still_refuses_another_offset(tmp_path: Path) -> None:
    paths = fixture(tmp_path, "UTC")
    trig = Path(json.loads(paths[1].read_text())["sources"]["fm"]["dataset_path"])
    trig.write_text(trig.read_text().replace('"2026-04-15T12:00:00"', '"2026-04-15T12:00:00+01:00"'))
    result = measure_runtime.execute_measure(*paths, read("sum_local", APRIL))
    assert outcome(result) == ("refused", "execution", "time_not_queryable")  # not a UTC instant
