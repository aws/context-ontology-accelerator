# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Admission refuses null, wrongly typed and malformed preset bindings without crashing."""

from __future__ import annotations

import pytest
from coa_common.fragment_contract import structural_errors

pytestmark = pytest.mark.unit


def _wire(presets: object, parameter: dict | None = None) -> dict:
    return {
        "memberKey": "m.id",
        "filters": [{"column": "m.topic", "op": "EQ", "param": "t"}],
        "parameters": [parameter or {"name": "t", "type": "ENTITY", "entityClass": "topic"}],
        "presets": presets,
    }


def test_null_preset_value_is_an_error() -> None:
    assert any("null" in e for e in structural_errors(_wire({"p": {"t": None}})))


def test_non_string_entity_preset_is_an_error() -> None:
    assert any("string" in e for e in structural_errors(_wire({"p": {"t": 7}})))


def test_non_string_entity_default_is_an_error() -> None:
    parameter = {"name": "t", "type": "ENTITY", "entityClass": "topic", "defaultValue": 7}
    assert any("string" in e for e in structural_errors(_wire({}, parameter)))


def test_non_string_enum_preset_is_an_error_even_if_its_text_is_allowed() -> None:
    parameter = {"name": "t", "type": "ENUM", "allowedValues": ["1", "2"]}
    assert any("string" in e for e in structural_errors(_wire({"p": {"t": 1}}, parameter)))


@pytest.mark.parametrize("bindings", [["t"], "t=jazz"])
def test_malformed_preset_bindings_are_an_error_not_a_crash(bindings: object) -> None:
    assert any("object" in e for e in structural_errors(_wire({"p": bindings})))


def test_string_entity_preset_is_accepted() -> None:
    assert structural_errors(_wire({"p": {"t": "jazz"}})) == []
