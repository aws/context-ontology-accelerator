# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A deploy keeps the deployed platform VPC's CIDR (``coa_vpc_cidr_guard`` in ``scripts/lib/deploy-context.sh``).

``vpc_cidr`` is not kept between deploys, and a different CIDR replaces the VPC and everything in it. A deployment
created with ``SCL_VPC_CIDR=10.40.0.0/16`` and deployed again from a shell without it used to synthesize
``10.0.0.0/16`` and replace the VPC. Now an unset ``SCL_VPC_CIDR`` takes the deployed CIDR, and a different one is
refused before cdk runs. Each test runs the guard against a stub ``aws``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_LIB = _ROOT / "scripts" / "lib" / "deploy-context.sh"
_AWS_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$AWS_STUB_LOG"
case "$1 $2" in
  "cloudformation describe-stacks")
    if [ -n "${AWS_STUB_STACK_ERROR:-}" ]; then echo "$AWS_STUB_STACK_ERROR" >&2; exit 254; fi
    echo "vpc-0abc" ;;
  "ec2 describe-vpcs") echo "$AWS_STUB_CIDR" ;;
  *) echo "unexpected aws invocation: $*" >&2; exit 2 ;;
esac
"""


def _guard(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "aws").write_text(_AWS_STUB)
    (tmp_path / "aws").chmod(0o755)
    script = (
        f'source "{_LIB}"; CONTEXT=(); coa_vpc_cidr_guard dev; coa_context_from_env; '
        'printf "%s\\n" "${CONTEXT[@]+${CONTEXT[@]}}"'
    )
    full = {k: v for k, v in os.environ.items() if not k.startswith("SCL_")}
    full |= {"PATH": f"{tmp_path}:{os.environ['PATH']}", "AWS_STUB_LOG": str(tmp_path / "aws.log"), **env}
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=full, check=False)


def test_an_unset_cidr_takes_the_deployed_one(tmp_path: Path) -> None:
    result = _guard(tmp_path, AWS_STUB_CIDR="10.40.0.0/16")
    assert result.returncode == 0, result.stderr
    assert "vpc_cidr=10.40.0.0/16" in result.stdout.splitlines()


def test_a_different_cidr_is_refused_before_cdk(tmp_path: Path) -> None:
    result = _guard(tmp_path, AWS_STUB_CIDR="10.40.0.0/16", SCL_VPC_CIDR="10.50.0.0/16")
    assert result.returncode == 1
    assert "replaces the VPC" in result.stderr


def test_the_default_cidr_deployed_passes_no_context(tmp_path: Path) -> None:
    result = _guard(tmp_path, AWS_STUB_CIDR="10.0.0.0/16")
    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("vpc_cidr=") for line in result.stdout.splitlines())


def test_a_new_deployment_has_no_network_stack_to_read(tmp_path: Path) -> None:
    result = _guard(tmp_path, AWS_STUB_STACK_ERROR="Stack with id coa-dev-network does not exist")
    assert result.returncode == 0, result.stderr


def test_any_other_lookup_error_stops_the_deploy(tmp_path: Path) -> None:
    result = _guard(tmp_path, AWS_STUB_STACK_ERROR="An error occurred (ExpiredToken)")
    assert result.returncode == 1
    assert "ExpiredToken" in result.stderr


def test_an_imported_vpc_is_not_read(tmp_path: Path) -> None:
    result = _guard(tmp_path, SCL_VPC_ID="vpc-0imported", AWS_STUB_CIDR="10.40.0.0/16")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "aws.log").exists()
