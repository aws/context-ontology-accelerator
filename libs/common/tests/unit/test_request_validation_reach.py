# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reach is step 2, before groupBy, segments and filters.

The opt-in reach matrix (``request_conformance.reach_cases`` on ``REACH_CATALOG``): a metric whose dataset has no
path to the entity is ``unreachable_dimension``, two paths ``ambiguous_join_path``, a path that is not many-to-one
``fan_out_refused``; each keeps its code with a bad segment, a bad groupBy or a bad filter added.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common import request_conformance as rc
from coa_common.request_validation import validate_request

pytestmark = pytest.mark.unit

CASES = rc.reach_cases()


def test_every_reach_kind_is_covered_with_its_later_variants() -> None:
    assert {code for _, _, code in CASES} == {"unreachable_dimension", "ambiguous_join_path", "fan_out_refused"}
    assert len(CASES) == 12 and len({name for name, _, _ in CASES}) == 12


@pytest.mark.parametrize(("case", "call", "expected"), CASES, ids=[c[0] for c in CASES])
def test_reach_is_refused_at_step_2(case: str, call: dict[str, Any], expected: str) -> None:
    refusal = validate_request(call, rc.REACH_CATALOG)
    assert refusal is not None and refusal.code == expected, (case, refusal)


def test_the_original_matrix_is_unchanged_on_the_wider_namespace() -> None:
    for name, call, expected in rc.all_cases():
        refusal = validate_request(call, rc.REACH_CATALOG)
        assert (refusal.code if refusal else "ok") == expected, name
