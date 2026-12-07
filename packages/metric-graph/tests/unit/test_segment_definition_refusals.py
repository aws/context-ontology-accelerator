# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Refused segment definitions name the rule and the location (segment part): the typed code, the JSON
pointer in the COA payload, the rule identifier and, for a syntax error in a text body, the 1-based line and column of
the offending token. Member and count compile text is unchanged (the golden test pins it)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import PLACED, SEGMENTS, TARGET, write_fixture

from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.runtime import execute

INDEX = len(SEGMENTS)
XSD_DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"  # the extra segment's position in the payload's metrics list


def refused(tmp_path: Path, body: str, **changes: object) -> dict[str, object]:
    segment = copy.deepcopy(SEGMENTS[2])
    segment.update(name="broken", body=body, **changes)
    metrics, sources, catalog = write_fixture(tmp_path, extra_segments=(segment,))
    return execute_measure(metrics, sources, catalog, {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"]})


@pytest.mark.parametrize(
    ("body", "line", "column", "code"),
    [
        (f"?member <{PLACED}> ?x . FILTER (?x ~ 3)", 1, len(f"?member <{PLACED}> ?x . FILTER (?x ") + 1,
         "unsupported_syntax"),
        (f"?member <{PLACED}> ?x .\n?x <{TARGET}> ?y", 2, len(f"?x <{TARGET}> ?y") + 1, "unsupported_syntax"),
        (f"?member <{PLACED}> ?x .\nFILTER (?x LIKE 3)", 2, len("FILTER (?x ") + 1, "unsupported_syntax"),
        ('?member "placed" ?x .', 1, len("?member ") + 1, "unsupported_syntax"),
        (f"?member <{PLACED}> ?x .\n  OPTIONAL", 2, 3, "unsupported_syntax"),
    ],
)  # fmt: skip
def test_a_syntax_error_in_a_text_body_names_its_line_and_column(
    tmp_path: Path, body: str, line: int, column: int, code: str
) -> None:
    result = refused(tmp_path, body)
    assert {key: result.get(key) for key in ("stage", "code", "path", "rule", "line", "column")} == {
        "stage": "definition",
        "code": code,
        "path": f"/metrics/{INDEX}/body",
        "rule": "segment.body.syntax",
        "line": line,
        "column": column,
    }


def test_other_segment_refusals_name_the_segment_and_the_rule(tmp_path: Path) -> None:
    result = refused(tmp_path, f"?member <{PLACED}> ?x .", presets={"p": {"nosuch": 1}})
    assert (result["code"], result.get("path"), result.get("rule"), result.get("line")) == (
        "bad_definition",
        f"/metrics/{INDEX}/presets/p",
        "segment.preset",
        None,
    )  # the rule and the preset, no longer the catch-all


def test_members_and_count_reads_carry_the_same_location(tmp_path: Path) -> None:
    segment = copy.deepcopy(SEGMENTS[2])
    segment.update(name="broken", body=f"?member <{PLACED}> ?x . FILTER (?x ~ 3)")
    metrics, sources, _ = write_fixture(tmp_path, extra_segments=(segment,))
    result = execute(metrics, sources, {"conditions": [{"metric": "buyers"}], "read": "count"})
    assert (result["code"], result.get("rule"), result.get("line")) == ("unsupported_syntax", "segment.body.syntax", 1)


@pytest.mark.parametrize(
    "changes",
    [
        {"parameters": {"window": {"type": "time_window"}}},  # an unknown parameter type
        {"body": 5},  # a body that is not a string
        {"colour": "red"},  # an extra property
        {"body": ""},  # an empty body
    ],
)
def test_schema_refusals_name_the_segment_and_the_rule(tmp_path: Path, changes: dict[str, object]) -> None:
    """Structural refusals carry a JSON pointer under the segment and a rule id."""
    others = {key: value for key, value in changes.items() if key != "body"}
    result = refused(tmp_path, changes.get("body", f"?member <{PLACED}> ?x ."), **others)  # type: ignore[arg-type]
    assert (result["code"], result.get("rule")) == ("schema_validation", "segment.schema")
    assert str(result.get("path", "")).startswith(f"/metrics/{INDEX}"), result


def test_a_missing_member_key_names_the_segment(tmp_path: Path) -> None:
    segment = copy.deepcopy(SEGMENTS[2])
    segment.update(name="broken")
    del segment["memberKey"]
    metrics, sources, _ = write_fixture(tmp_path, extra_segments=(segment,))
    result = execute(metrics, sources, {"conditions": [{"metric": "buyers"}], "read": "count"})
    assert (result["code"], result.get("path"), result.get("rule")) == (
        "schema_validation", f"/metrics/{INDEX}", "segment.schema"
    )  # fmt: skip


@pytest.mark.parametrize(
    ("changes", "path"),
    [
        ({"parameters": {"window": {"type": "time_window"}}}, "/parameters/window"),
        ({"parameters": {"minimum": {"type": "weird", "binding": {"kind": "literal", "datatype": XSD_DECIMAL}}}},
         "/parameters/minimum"),
    ],
)  # fmt: skip
def test_a_one_of_failure_points_at_the_offending_element(
    tmp_path: Path, changes: dict[str, object], path: str
) -> None:
    """A parameter that matches no oneOf branch is named, not a sibling inside one branch."""
    result = refused(tmp_path, f"?member <{PLACED}> ?x .", **changes)
    assert (result["code"], result.get("path"), result.get("rule")) == (
        "schema_validation", f"/metrics/{INDEX}{path}", "segment.schema"
    )  # fmt: skip
