# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A decimal's digits are counted exactly, beyond Python's 28-digit context.

Scale and precision are checked on the value as written, with no rounding: 29 fraction digits never fit scale 2, a
26-digit whole part with 3 fraction digits never fits scale 2, a 29-digit integer of nines fits precision 29, and a
38-digit value fits (38, 2). A zero has no digits, however it is written (0.000, 0e5, -0.00, 0E-400).
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_common import filter_options
from coa_common.governed_model.datasets import Field

pytestmark = pytest.mark.unit

CASES = [
    ((5, 2), "0.10000000000000000000000000001", "invalid_type"),
    ((None, 2), "12345678901234567890123456.785", "invalid_type"),
    ((29, 0), "9" * 29, None),
    ((29, 0), "9" * 30, "invalid_type"),
    ((38, 2), "9" * 36 + ".99", None),
    ((38, 2), "9" * 37 + ".99", "invalid_type"),
    ((5, 2), "100.10", None),
    ((5, 2), "1.500", None),
    ((3, 1), "0.000", None),
    ((3, 1), "0e5", None),
    ((3, 0), "-0.00", None),
    ((3, 1), "0.000000", None),
    ((38, 2), "0E-400", None),
    ((38, 2), "0E+400", None),
]


@pytest.mark.parametrize(("bounds", "text", "code"), CASES, ids=[f"{b}-{t[:12]}" for b, t, _ in CASES])
def test_decimal_digits_are_counted_exactly(bounds: tuple[int | None, int], text: str, code: str | None) -> None:
    precision, scale = bounds
    field = Field("n", "decimal", "n", filterable=True, precision=precision, scale=scale)
    refusal = filter_options.validate(
        [{"dimension": "t.n", "operator": "gt", "values": [Decimal(text)]}], {"t.n": field}
    )
    assert (refusal and refusal.code) == code
