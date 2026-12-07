# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``deploy-env.sh synth`` refuses a context file whose VPC CIDR differs from the deployed platform VPC's.

The reviewed-assembly deploy synthesizes from a context file, so its ``vpc_cidr`` (absent means 10.0.0.0/16) is what
the network stack gets. A context file without it, for a deployment created on 10.40.0.0/16, would replace the VPC.
deploy.sh and deploy-serve.sh already keep the deployed CIDR (``coa_vpc_cidr_guard``); this path refuses the mismatch
before cdk runs instead, since the reviewed context file must say what is deployed. Stub ``aws`` and ``npx``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "infra" / "scripts" / "deploy-env.sh"
_AWS_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$AWS_STUB_LOG"
case "$1 $2" in
  "cloudformation describe-stacks") echo "vpc-0abc" ;;
  "ec2 describe-vpcs") echo "$AWS_STUB_CIDR" ;;
  *) echo "unexpected aws invocation: $*" >&2; exit 2 ;;
esac
"""


def _synth(tmp_path: Path, context: dict[str, object], deployed: str) -> subprocess.CompletedProcess[str]:
    for name, body in (("aws", _AWS_STUB), ("npx", '#!/usr/bin/env bash\nprintf "%s\\n" "$@"\n')):
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)
    (tmp_path / "context.json").write_text(json.dumps(context))
    env = {k: v for k, v in os.environ.items() if not k.startswith("SCL_")}
    env |= {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "AWS_STUB_LOG": str(tmp_path / "aws.log"),
        "AWS_STUB_CIDR": deployed,
        "COA_DEPLOY_PROFILE": "p",
        "COA_DEPLOY_REGION": "us-east-1",
        "COA_DEPLOY_CONTEXT": str(tmp_path / "context.json"),
    }
    return subprocess.run(
        ["bash", str(_SCRIPT), "synth", str(tmp_path / "out")], capture_output=True, text=True, env=env, check=False
    )


def test_a_context_without_the_deployed_cidr_is_refused_before_cdk(tmp_path: Path) -> None:
    result = _synth(tmp_path, {"env": "dev"}, deployed="10.40.0.0/16")
    assert result.returncode == 1
    assert "replaces the VPC" in result.stderr
    assert "synth" not in result.stdout


def test_a_context_naming_the_deployed_cidr_synthesizes(tmp_path: Path) -> None:
    result = _synth(tmp_path, {"env": "dev", "vpc_cidr": "10.40.0.0/16"}, deployed="10.40.0.0/16")
    assert result.returncode == 0, result.stderr
    assert "vpc_cidr=10.40.0.0/16" in result.stdout.splitlines()


def test_the_default_cidr_deployed_needs_no_key(tmp_path: Path) -> None:
    result = _synth(tmp_path, {"env": "dev"}, deployed="10.0.0.0/16")
    assert result.returncode == 0, result.stderr


def test_an_imported_vpc_is_not_read(tmp_path: Path) -> None:
    result = _synth(tmp_path, {"env": "dev", "vpc_id": "vpc-0imported"}, deployed="10.40.0.0/16")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "aws.log").exists()
