# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed object's id is checked as the whole value: a trailing newline is not part of it."""

from __future__ import annotations

import pytest
from coa_metrics.api.contract import check_governed_id

pytestmark = pytest.mark.unit


def test_an_id_with_a_trailing_newline_is_refused() -> None:
    assert check_governed_id("revenue_total\n", "id") == "id must contain only letters, digits and underscores"


def test_the_same_id_without_it_is_kept() -> None:
    assert check_governed_id("revenue_total", "id") is None
