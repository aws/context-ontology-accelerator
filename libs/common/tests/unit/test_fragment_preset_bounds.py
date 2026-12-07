# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Preset values are validated at admission like defaults: within bounds, of the declared type."""

from __future__ import annotations

import pytest
from coa_common.fragment_contract import structural_errors

pytestmark = pytest.mark.unit


def _wire(preset_value: object, *, ptype: str = "NUMBER") -> dict:
    parameter = (
        {"name": "t", "type": "NUMBER", "minimum": 0, "maximum": 1}
        if ptype == "NUMBER"
        else {"name": "t", "type": "ENUM", "allowedValues": ["observed", "modeled"]}
    )
    return {
        "memberKey": "m.id",
        "filters": [{"column": "m.score", "op": "GTE", "param": "t"}],
        "parameters": [parameter],
        "presets": {"fanatics": {"t": preset_value}},
    }


def test_preset_value_outside_the_bounds_is_an_error() -> None:
    # The fanatics preset sets threshold 2 outside the allowed bounds [0, 1].
    assert any("outside" in e for e in structural_errors(_wire("2"))), structural_errors(_wire("2"))


def test_preset_value_that_is_not_a_number_is_an_error() -> None:
    assert any("not a number" in e for e in structural_errors(_wire("high")))


@pytest.mark.parametrize("value", ["0", "1", "0.8"])
def test_preset_value_within_the_bounds_is_accepted(value: str) -> None:
    assert structural_errors(_wire(value)) == []


def test_enum_preset_value_must_be_allowed() -> None:
    assert any("not an allowed value" in e for e in structural_errors(_wire("guessed", ptype="ENUM")))
    assert structural_errors(_wire("modeled", ptype="ENUM")) == []
