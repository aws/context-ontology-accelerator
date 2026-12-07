# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ONE request validator, coa_common.request_validation.validate_request, and the one request-level matrix.

The matrix is coa_common.request_conformance; the handler, tier1 and graph run the same calls through their entry
points. The validator stops at the first failing step: shape, metric and entity, segments, groupBy, filters.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from coa_common.request_conformance import CATALOG, all_cases

pytestmark = pytest.mark.unit

CASES = all_cases()


def _outcome(call: dict[str, Any]) -> str:
    validator = importlib.import_module("coa_common.request_validation")
    refusal = validator.validate_request(call, CATALOG, allow_exclusion=True)
    return "ok" if refusal is None else str(refusal.code)


@pytest.mark.parametrize(("case", "call", "expected"), CASES, ids=[c[0] for c in CASES])
def test_the_request_validator_agrees_with_the_matrix(case: str, call: dict[str, Any], expected: str) -> None:
    assert _outcome(call) == expected, case


def test_the_matrix_names_each_case_once() -> None:
    assert len({c[0] for c in CASES}) == len(CASES)
