# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A metric excluded twice with different cutoffs declines instead of keeping only the stated one."""

from __future__ import annotations

import pytest

import tests.unit.tier1_answer_harness as harness

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _routed(question: str) -> int | None:
    return await harness.Chat(rewrite=question, history=[]).count(question)


async def test_an_excluded_metric_with_a_second_cutoff_declines() -> None:
    # Not over 100 and not over 250 is not over 100: customers 3 to 7 (5). Keeping only "over 250" answers 7.
    assert await _routed("How many customers are not big spenders and did not spend over 250?") is None


@pytest.mark.parametrize(
    ("question", "count"),
    [
        ("How many customers are not big spenders?", 5),
        ("How many customers did not spend over 250?", 7),
        # Included copies still merge into the stated cutoff: customers 1, 2, 3.
        ("How many big spenders spent more than 50?", 3),
    ],
)
async def test_a_single_exclusion_and_an_included_cutoff_still_answer(question: str, count: int) -> None:
    assert await _routed(question) == count
