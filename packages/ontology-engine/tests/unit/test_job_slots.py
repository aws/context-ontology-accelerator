# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The per-process validation concurrency pool."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_ontology.validation.job_slots import JobSlots

pytestmark = pytest.mark.unit


def test_admits_up_to_the_limit_and_frees_on_release() -> None:
    slots = JobSlots(2)
    assert slots.try_acquire("a") is True
    assert slots.try_acquire("b") is True
    assert slots.try_acquire("c") is False
    assert slots.in_use() == 2

    slots.release("a")
    assert slots.try_acquire("c") is True
    assert slots.in_use() == 2


def test_a_release_without_an_acquire_is_an_error() -> None:
    slots = JobSlots(1)
    assert slots.try_acquire("a")
    slots.release("a")
    with pytest.raises(KeyError):
        slots.release("a")
    with pytest.raises(KeyError):
        slots.release("never-acquired")
    assert slots.in_use() == 0


def test_oldest_age_is_measured_from_the_earliest_held_slot() -> None:
    slots = JobSlots(3)
    with patch("coa_ontology.validation.job_slots.time") as fake_time:
        fake_time.monotonic.return_value = 100.0
        assert slots.oldest_age_seconds() == 0.0
        slots.try_acquire("old")
        fake_time.monotonic.return_value = 160.0
        slots.try_acquire("new")
        fake_time.monotonic.return_value = 400.0
        assert slots.oldest_age_seconds() == 300.0

        slots.release("old")
        assert slots.oldest_age_seconds() == 240.0
