# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ONE filter validator, coa_common.filter_options.validate, and the one check-order matrix every layer runs.

The matrix is coa_common.filter_conformance; the handler, tier1 and graph run the same cases through their entry
points.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common import filter_conformance, filter_options
from coa_common.filter_conformance import CASES, DECLARED, MULTI, NUMERIC, mapped
from coa_common.governed_model.datasets import Field

pytestmark = pytest.mark.unit

FIELDS = {
    name: Field(
        name.split(".")[1],
        doc["datatype"],
        filterable=doc["filterable"],
        allowed_values=tuple(doc.get("allowedValues", ())),
    )
    for name, doc in DECLARED.items()
}


def outcome(filters: list[Any]) -> str:
    refusal = filter_options.validate([mapped(f) for f in filters], FIELDS, legacy_ops="smithy")  # the public reading
    return "ok" if refusal is None else refusal.code


@pytest.mark.parametrize(("case", "rules", "entry", "expected"), CASES, ids=[c[0] for c in CASES])
def test_one_filter(case: str, rules: str, entry: Any, expected: str) -> None:
    assert outcome([entry]) == expected, (case, rules)


@pytest.mark.parametrize(("case", "rules", "filters", "expected"), MULTI, ids=[c[0] for c in MULTI])
def test_the_steps_run_across_all_filters(case: str, rules: str, filters: list[Any], expected: str) -> None:
    assert outcome(filters) == expected, (case, rules)


@pytest.mark.parametrize(("case", "rules", "entry", "expected"), NUMERIC, ids=[c[0] for c in NUMERIC])
def test_allowed_numbers_compare_as_exact_decimals(case: str, rules: str, entry: Any, expected: str) -> None:
    assert outcome([entry]) == expected, (case, rules)


def test_the_matrix_has_all_59_single_filter_cases() -> None:
    assert len(CASES) == 59 and len({c[0] for c in CASES}) == 59
    assert len(filter_conformance.all_cases()) == 59 + len(MULTI) + len(NUMERIC)
