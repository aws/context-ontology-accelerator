# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Inside step 1 the handler answers the shared validator's code.

Every ordered pair of the matrix's step-1 violations, merged into one call, gets the code that
``request_validation.shape_refusal`` gives that call, with 0 executions; the shared validator's order is canonical.
(A call the generated request model refuses with its 400 is the same step, as in the matrix test.)
"""

from __future__ import annotations

import itertools
from typing import Any

import pytest
from coa_common import request_validation
from coa_common.request_conformance import LEVEL1

from .test_evaluate_metrics_request_matrix import _namespace
from .test_evaluate_metrics_segment_logic import _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

PAIRS = [(f"{a[0]}+{b[0]}", {**a[1], **b[1]}) for a, b in itertools.permutations(LEVEL1, 2)]


@pytest.mark.parametrize(("pair", "call"), PAIRS, ids=[p[0] for p in PAIRS])
def test_two_step_one_violations_get_the_shared_validator_s_code(pair: str, call: dict[str, Any]) -> None:
    expected = request_validation.shape_refusal(call, max_segments=8)
    assert expected is not None, pair
    _namespace()
    status, body, executor, seen = _sql(call)
    if status == 400:
        return
    assert (body["status"], body.get("code"), body["answerExecutions"], seen) == ("refused", expected.code, 0, []), (
        pair,
        body,
    )
