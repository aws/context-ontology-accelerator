# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Tier 1 refresh interval comes from SERVE_TIER1_REFRESH_INTERVAL_S, default unchanged.

A console-created metric reaches Tier 1 only at the next full refresh once the namespace's one lazy on-miss lookup
of the cycle has run, so coa-dev sets 60 s. Anything that is not a whole number of seconds in [60, 86400] keeps the
hourly default: a bad value must not turn into a tight Neptune polling loop.
"""

import os
import subprocess
import sys

import pytest
from coa_serve.tier1.metric_resolver import DEFAULT_REFRESH_INTERVAL_S, refresh_interval_s

pytestmark = pytest.mark.unit

ENV = "SERVE_TIER1_REFRESH_INTERVAL_S"


def test_the_default_stays_one_hour() -> None:
    assert DEFAULT_REFRESH_INTERVAL_S == 3600
    assert refresh_interval_s({}) == 3600


@pytest.mark.parametrize(("value", "seconds"), [("60", 60), ("300", 300), ("86400", 86400), (" 120 ", 120)])
def test_a_whole_number_of_seconds_in_range_is_used(value: str, seconds: int) -> None:
    assert refresh_interval_s({ENV: value}) == seconds


@pytest.mark.parametrize("value", ["", "abc", "0", "-60", "59", "30", "86401", "60.5", "1e3", "0x3c"])
def test_anything_else_keeps_the_hourly_default(value: str) -> None:
    assert refresh_interval_s({ENV: value}) == 3600


def test_the_module_interval_is_read_from_the_environment_at_import() -> None:
    probe = "from coa_serve.tier1 import metric_resolver as m; print(m.REFRESH_INTERVAL_S)"
    env = {key: val for key, val in os.environ.items() if key != ENV}
    unset = subprocess.run([sys.executable, "-B", "-c", probe], env=env, capture_output=True, text=True, check=True)
    sixty = subprocess.run(
        [sys.executable, "-B", "-c", probe], env={**env, ENV: "60"}, capture_output=True, text=True, check=True
    )
    assert unset.stdout.strip() == "3600"
    assert sixty.stdout.strip() == "60"
