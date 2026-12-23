# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The per-process validation concurrency pool."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from unittest.mock import patch

import pytest
from coa_ontology.validation import job_slots
from coa_ontology.validation.job_slots import JobSlots, limit_from_env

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


@pytest.mark.parametrize("value", [None, "", "   "])
def test_unset_limit_uses_the_default(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("TEST_JOB_LIMIT", raising=False)
    else:
        monkeypatch.setenv("TEST_JOB_LIMIT", value)
    assert limit_from_env("TEST_JOB_LIMIT", 4) == 4


@pytest.mark.parametrize(("value", "expected"), [("1", 1), ("2", 2), ("7", 7), (" 8 ", 8), ("16", 16)])
def test_configured_limit_is_used(monkeypatch: pytest.MonkeyPatch, value: str, expected: int) -> None:
    monkeypatch.setenv("TEST_JOB_LIMIT", value)
    assert limit_from_env("TEST_JOB_LIMIT", 4) == expected


@pytest.mark.parametrize("value", ["abc", "2.5", "-1", "four"])
def test_malformed_limit_falls_back_to_the_default(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("TEST_JOB_LIMIT", value)
    assert limit_from_env("TEST_JOB_LIMIT", 4) == 4


@pytest.mark.parametrize("value", ["0", "17"])
def test_out_of_range_limit_falls_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    monkeypatch.setenv("TEST_JOB_LIMIT", value)
    with caplog.at_level(logging.WARNING, logger=job_slots.__name__):
        assert limit_from_env("TEST_JOB_LIMIT", 4) == 4
    assert any("job_limit_rejected" in r.getMessage() and "TEST_JOB_LIMIT" in r.getMessage() for r in caplog.records)


def test_both_validation_pools_read_their_limit_from_the_environment() -> None:
    """The pools are built at import, so check them in a fresh interpreter with the variables set."""
    code = (
        "from coa_ontology import proposals\n"
        "from coa_ontology.validation.routers import validate\n"
        "print(validate._job_slots.limit, validate.MAX_CONCURRENT_VALIDATION_JOBS,"
        " proposals._proposal_validation_slots.limit, proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS)\n"
    )
    env = {**os.environ, "MAX_CONCURRENT_VALIDATION_JOBS": "7", "MAX_CONCURRENT_PROPOSAL_VALIDATIONS": "3"}
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["7", "7", "3", "3"]
