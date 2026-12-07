# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The peering context reads a stack output's value only, never the CLI's warnings.

``_coa_test_stack_output`` (``scripts/lib/jdbc-peering.sh``) feeds the test stack's peer CIDRs into the deploy context.
A CLI warning on a successful ``describe-stacks`` (a deprecated-Python notice, say) must not become part of that
value; on a failure the message still reaches the operator and stops the deploy.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_LIB = _ROOT / "scripts" / "lib" / "jdbc-peering.sh"
_AWS_STUB = """#!/usr/bin/env bash
echo "${AWS_STUB_WARNING:-}" >&2
if [ -n "${AWS_STUB_FAIL:-}" ]; then echo "$AWS_STUB_FAIL" >&2; exit 254; fi
echo "10.20.0.0/16"
"""


def _output(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    stub = tmp_path / "aws"
    stub.write_text(_AWS_STUB)
    stub.chmod(0o755)
    script = f'source "{_LIB}"; _coa_test_stack_output test-stack PeerCidrs; printf "%s" "$_COA_STACK_OUTPUT"'
    full_env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", **env}
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=full_env, check=False)


def test_a_warning_on_success_is_not_part_of_the_value(tmp_path: Path) -> None:
    result = _output(tmp_path, AWS_STUB_WARNING="WARNING: Python 3.8 is deprecated")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "10.20.0.0/16"


def test_a_failure_still_stops_with_the_cli_message(tmp_path: Path) -> None:
    result = _output(tmp_path, AWS_STUB_FAIL="An error occurred (ExpiredToken)")
    assert result.returncode == 1
    assert "ExpiredToken" in result.stderr


def test_a_missing_stack_is_an_empty_value(tmp_path: Path) -> None:
    result = _output(tmp_path, AWS_STUB_FAIL="Stack with id test-stack does not exist")
    assert (result.returncode, result.stdout) == (0, "")
