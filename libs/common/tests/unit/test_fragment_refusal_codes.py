# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Definition-stage refusals carry a typed code: out_of_bounds or schema_validation."""

from __future__ import annotations

import copy

import pytest
from coa_common.fragment_contract import structural_errors, structural_refusals

pytestmark = pytest.mark.unit

AFFINITY = {
    "memberKey": "m.member_id",
    "joins": [{"table": "affinities", "alias": "a", "on": [{"left": "a.member_id", "right": "m.member_id"}]}],
    "filters": [
        {"column": "a.topic", "op": "EQ", "param": "topic"},
        {"column": "a.score", "op": "GTE", "param": "threshold"},
        {"column": "a.evidence", "op": "EQ", "param": "evidence"},
    ],
    "parameters": [
        {"name": "topic", "type": "ENTITY", "entityClass": "topic"},
        {"name": "threshold", "type": "NUMBER", "minimum": 0, "maximum": 1, "defaultValue": "0.5"},
        {"name": "evidence", "type": "ENUM", "allowedValues": ["observed", "modeled"], "defaultValue": "observed"},
    ],
    "presets": {"fanatics": {"threshold": "0.8"}, "anyone": {"threshold": "0"}},
}


def _variant(edit) -> dict:
    fragment = copy.deepcopy(AFFINITY)
    edit(fragment)
    return fragment


def _codes(fragment: dict) -> list[str]:
    return [code for code, _ in structural_refusals(fragment)]


def _threshold(fragment: dict) -> dict:
    return fragment["parameters"][1]


def test_valid_definition_has_no_refusals() -> None:
    assert structural_refusals(AFFINITY) == []


def test_preset_outside_its_bounds_is_out_of_bounds() -> None:
    # A preset outside the parameter's bounds is refused.
    assert _codes(_variant(lambda f: f["presets"]["fanatics"].update(threshold="2"))) == ["out_of_bounds"]


def test_default_outside_its_bounds_is_out_of_bounds() -> None:
    assert _codes(_variant(lambda f: _threshold(f).update(defaultValue="11"))) == ["out_of_bounds"]


def test_null_default_is_schema_validation() -> None:
    # An explicit null default is refused.
    assert _codes(_variant(lambda f: _threshold(f).update(defaultValue=None))) == ["schema_validation"]


def _inverted(f: dict) -> None:
    _threshold(f).update(minimum=1, maximum=0)
    del _threshold(f)["defaultValue"]
    f["presets"] = {}


def test_minimum_above_maximum_is_schema_validation() -> None:
    # Inverted lower and upper bounds are refused.
    assert _codes(_variant(_inverted)) == ["schema_validation"]


def test_unsafe_join_table_is_schema_validation() -> None:
    # An invalid table identifier is refused.
    assert _codes(_variant(lambda f: f["joins"][0].update(table="affinities a; DROP TABLE members --"))) == [
        "schema_validation"
    ]


def test_unsafe_filter_column_is_schema_validation() -> None:
    # An invalid column identifier is refused.
    assert _codes(_variant(lambda f: f["filters"][0].update(column="a.topic OR 1=1"))) == ["schema_validation"]


def test_messages_are_the_structural_errors() -> None:
    fragment = _variant(lambda f: f["presets"]["fanatics"].update(threshold="2"))
    assert [message for _, message in structural_refusals(fragment)] == structural_errors(fragment)


def test_unknown_parameter_type_is_schema_validation() -> None:
    # An unknown parameter type is refused at admission, before the record is parsed.
    assert _codes(_variant(lambda f: f["parameters"][2].update(type="PERCENT"))) == ["schema_validation"]


def _one_parameter(ptype: str) -> dict:
    return {
        "memberKey": "m.id",
        "filters": [{"column": "m.x", "op": "EQ", "param": "p"}],
        "parameters": [{"name": "p", "type": ptype, "allowedValues": ["a"]}],
    }


@pytest.mark.parametrize("ptype", ["NUMBER", "ENUM", "ENTITY", "number", "entity"])
def test_declared_parameter_types_are_accepted(ptype: str) -> None:
    assert structural_refusals(_one_parameter(ptype)) == []


@pytest.mark.parametrize("ptype", ["TIME_WINDOW", "time_window"])
def test_a_time_window_parameter_is_refused_at_admission(ptype: str) -> None:
    """No definition path accepts TIME_WINDOW; time goes through timeRange."""
    refusals = structural_refusals(_one_parameter(ptype))
    assert [code for code, _ in refusals] == ["schema_validation"]
    assert "timeRange" in refusals[0][1]
