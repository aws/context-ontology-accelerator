# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An explicit null default is refused; an omitted default stays omitted."""

from __future__ import annotations

import pytest
from coa_common.fragment_contract import FragmentSpec, MetricParameter, structural_errors

pytestmark = pytest.mark.unit


def _wire(parameter: dict) -> dict:
    return {
        "memberKey": "m.id",
        "filters": [{"column": "m.score", "op": "GTE", "param": "t"}],
        "parameters": [parameter],
    }


def test_explicit_null_default_is_a_structural_error() -> None:
    errors = structural_errors(_wire({"name": "t", "type": "NUMBER", "defaultValue": None}))
    assert any("null" in e for e in errors), errors


def test_omitted_default_is_not_an_error() -> None:
    assert structural_errors(_wire({"name": "t", "type": "NUMBER"})) == []


def test_storage_writer_omits_an_absent_default() -> None:
    spec = FragmentSpec(member_key="m.id", parameters=[MetricParameter(name="t", type="number")])
    assert "default" not in spec.to_dict()["parameters"][0]


def test_stored_null_default_from_the_earlier_writer_reads_as_omitted() -> None:
    spec = FragmentSpec.from_json(
        '{"member_key": "m.id", "parameters": [{"name": "t", "type": "number", "default": null}]}'
    )
    assert spec.parameters[0].default is None
