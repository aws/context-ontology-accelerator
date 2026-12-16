# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The lane's own unit tests pass in a shell with a dead proxy and a profile that does not exist."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_LIFECYCLE = Path(__file__).with_name("test_lifecycle.py")


def test_lifecycle_tests_pass_under_a_hostile_shell() -> None:
    env = {
        **os.environ,
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "HTTP_PROXY": "http://127.0.0.1:9",
        "AWS_PROFILE": "coa-local-aws-does-not-exist",
    }
    env.pop("COA_AWS_TARGET", None)
    command = [sys.executable, "-m", "pytest", str(_LIFECYCLE), "-m", "unit", "-q", "-p", "no:cacheprovider"]
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=240)
    assert result.returncode == 0, result.stdout[-2000:]
