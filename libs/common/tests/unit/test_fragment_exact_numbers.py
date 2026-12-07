# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stored fragment numbers are decoded exactly, or refused, never rounded to a float."""

from __future__ import annotations

import json

import pytest
from coa_common.fragment_contract import FragmentSpec

pytestmark = pytest.mark.unit

_EXACT = "6.0000000000000000001"


def _stored(parameter: dict, presets: dict | None = None) -> str:
    # The literal number token goes into the stored text unchanged: json.dumps cannot write it.
    body = json.dumps({"member_key": "m.id", "parameters": ["PARAM"], "presets": presets or {}})
    return body.replace('"PARAM"', json.dumps(parameter).replace('"NUM"', _EXACT))


def test_bound_a_double_cannot_carry_is_refused_on_readback() -> None:
    with pytest.raises(ValueError, match="exactly"):
        FragmentSpec.from_json(_stored({"name": "t", "type": "number", "minimum": "NUM"}))


def test_carried_bound_reads_back_with_its_decimal_value() -> None:
    spec = FragmentSpec.from_json(
        '{"member_key": "m.id", "parameters": [{"name": "t", "type": "number", "minimum": 0.1}]}'
    )
    assert str(spec.parameters[0].minimum) == "0.1"


def test_numeric_default_reads_back_exactly() -> None:
    spec = FragmentSpec.from_json(_stored({"name": "t", "type": "number", "default": "NUM"}))
    assert spec.parameters[0].default == _EXACT


def test_numeric_preset_value_reads_back_exactly() -> None:
    raw = _stored({"name": "t", "type": "number"}).replace(
        '"presets": {}', '"presets": {"strict": {"t": ' + _EXACT + "}}"
    )
    assert FragmentSpec.from_json(raw).presets == {"strict": {"t": _EXACT}}
