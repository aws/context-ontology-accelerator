# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exact-number decoding keeps the ValueError contract and never leaks Decimal into storage."""

from __future__ import annotations

import json

import pytest
from coa_common.fragment_contract import FragmentSpec, wire_number_errors

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "record",
    [
        {"member_key": "m.id", "parameters": 5},
        {"member_key": "m.id", "measures": 5},
        {"member_key": "m.id", "measures": [{"name": "n", "agg": "count", "parameters": None}]},
        {"member_key": "m.id", "measures": [{"name": "n", "agg": "sum", "column": "m.x", "parameters": 5}]},
        {"member_key": "m.id", "measures": [{"name": "n", "agg": "sum", "column": "m.x", "parameters": {"t": 1}}]},
    ],
)
def test_malformed_record_is_a_value_error(record: dict) -> None:
    with pytest.raises(ValueError):
        FragmentSpec.from_dict(record)


@pytest.mark.parametrize("fragment", [{"parameters": 5}, {"measures": 5}, {"measures": [{"parameters": 5}]}])
def test_malformed_wire_fragment_reports_no_number_errors(fragment: dict) -> None:
    assert wire_number_errors(fragment) == []


def test_numeric_allowed_values_round_trip_through_storage() -> None:
    spec = FragmentSpec.from_json(
        '{"member_key": "m.id", "parameters": [{"name": "e", "type": "enum", "allowed_values": [1.5, 2]}]}'
    )
    assert json.loads(spec.to_json())["parameters"][0]["allowed_values"] == ["1.5", 2]


def test_non_finite_bound_is_refused() -> None:
    with pytest.raises(ValueError, match="finite"):
        FragmentSpec.from_dict(
            {"member_key": "m.id", "parameters": [{"name": "t", "type": "number", "maximum": float("inf")}]}
        )


def test_stored_numeric_filter_value_stays_a_number() -> None:
    spec = FragmentSpec.from_json(
        '{"member_key": "m.id", "filters": [{"column": "m.score", "op": "eq", "value": 0.5}]}'
    )
    assert spec.filters[0].value == 0.5
    assert isinstance(spec.filters[0].value, float)
