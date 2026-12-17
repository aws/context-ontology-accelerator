# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A segment parameter stated as ``{"operator": op, "value": v}`` on a layer that serves stated operators.

On such a layer a number parameter takes eq, gt, gte, lt or lte with one value, or between with a low then a high,
each within the parameter's bounds. A layer that does not serve them reads the object as a plain value and refuses
it, and a preset's fixed parameter takes no stated operator.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from coa_common import request_conformance as rc
from coa_common.request_validation import validate_request

pytestmark = pytest.mark.unit


@dataclasses.dataclass(frozen=True)
class _Serving(rc.Catalog):
    serves_param_operators: bool = True


FLOOR = rc.Parameter("floor", "number", minimum=0, maximum=10)
REGION = rc.Parameter("region", "enum", allowed_values=("east", "west"))
SEGMENT = rc.Segment(
    "credit_at_least", "customers", "customer", {"floor": FLOOR, "region": REGION}, {"low": {"floor": 1}}
)
FIELDS = {f.name: getattr(rc.CATALOG, f.name) for f in dataclasses.fields(rc.Catalog)}
SERVING = _Serving(**{**FIELDS, "segments": {"credit_at_least": SEGMENT}})
PLAIN = dataclasses.replace(rc.CATALOG, segments={"credit_at_least": SEGMENT})


def _code(params: dict[str, Any], catalog: Any = SERVING, preset: str | None = None) -> str | None:
    entry: dict[str, Any] = {"segment": "credit_at_least", "params": {"region": "east", **params}}
    if preset is not None:
        entry["preset"] = preset
    refusal = validate_request({**rc.SUM, "segments": [entry]}, catalog)
    return refusal.code if refusal else None


def test_a_layer_that_does_not_serve_operators_reads_the_object_as_a_value() -> None:
    assert _code({"floor": {"operator": "gte", "value": 5}}, PLAIN) == "invalid_shape"


@pytest.mark.parametrize("operator", ["eq", "gt", "gte", "lt", "lte"])
def test_a_one_value_operator_on_a_number_is_accepted(operator: str) -> None:
    assert _code({"floor": {"operator": operator, "value": 5}}) is None


@pytest.mark.parametrize(
    ("value", "code"),
    [([2, 8], None), ([4, 4], None), ([5], "invalid_shape"), ([1, 2, 3], "invalid_shape"), (5, "invalid_shape")],
)
def test_between_takes_a_low_and_a_high(value: object, code: str | None) -> None:
    assert _code({"floor": {"operator": "between", "value": value}}) == code


def test_between_refuses_a_low_above_its_high() -> None:
    assert _code({"floor": {"operator": "between", "value": [8, 2]}}) == "invalid_shape"


def test_a_one_value_operator_refuses_a_list() -> None:
    assert _code({"floor": {"operator": "gte", "value": [5]}}) == "invalid_shape"


@pytest.mark.parametrize(
    "params",
    [{"floor": {"operator": "like", "value": 5}}, {"region": {"operator": "eq", "value": "east"}}],
)
def test_an_unknown_operator_or_one_on_a_non_number_is_refused(params: dict[str, Any]) -> None:
    assert _code(params) == "not_in_enum"


@pytest.mark.parametrize("value", [11, [2, 11], [-1, 3]])
def test_each_bound_is_held_to_the_parameter_range(value: object) -> None:
    operator = "between" if isinstance(value, list) else "gte"
    assert _code({"floor": {"operator": operator, "value": value}}) == "out_of_bounds"


def test_a_preset_fixed_parameter_takes_no_stated_operator() -> None:
    assert _code({"floor": {"operator": "eq", "value": 1}}, preset="low") == "binding_conflict"
    assert _code({"floor": 1}, preset="low") is None
