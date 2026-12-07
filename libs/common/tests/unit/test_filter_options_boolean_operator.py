# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""In the shared validator, a boolean takes equals and notEquals only.

An ordering operator (gt, gte, lt, lte) on a boolean field is ``invalid_type`` at step 4, the type step, which runs
across ALL filters before any filter's allowed values (step 5): it beats another filter's ``not_in_enum`` in either
order. equals and notEquals on a boolean are admitted.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common import filter_options
from coa_common.governed_model.datasets import Field

pytestmark = pytest.mark.unit

FIELDS = {
    "t.vip": Field("vip", "boolean", "vip", filterable=True),
    "t.tier": Field("tier", "string", "tier", filterable=True, allowed_values=("gold", "silver")),
}
NOT_ALLOWED = {"dimension": "t.tier", "operator": "equals", "values": ["bronze"]}


def _code(*filters: dict[str, Any]) -> str | None:
    refusal = filter_options.validate(list(filters), FIELDS)
    return refusal.code if refusal else None


@pytest.mark.parametrize("operator", ["gt", "gte", "lt", "lte"])
def test_an_ordering_operator_on_a_boolean_is_invalid_type(operator: str) -> None:
    assert _code({"dimension": "t.vip", "operator": operator, "values": [True]}) == "invalid_type"


@pytest.mark.parametrize("operator", ["gt", "lte"])
def test_it_beats_another_filter_s_allowed_values_in_either_order(operator: str) -> None:
    boolean = {"dimension": "t.vip", "operator": operator, "values": [True]}
    assert (_code(NOT_ALLOWED, boolean), _code(boolean, NOT_ALLOWED)) == ("invalid_type", "invalid_type")


@pytest.mark.parametrize("operator", ["equals", "notEquals"])
def test_equals_and_not_equals_on_a_boolean_are_admitted(operator: str) -> None:
    assert _code({"dimension": "t.vip", "operator": operator, "values": [True, False]}) is None


def test_the_legacy_form_follows_the_same_rule() -> None:
    assert _code({"field": "t.vip", "op": "gte", "value": True}) == "invalid_type"
    assert _code({"field": "t.vip", "op": "eq", "value": True}) is None
