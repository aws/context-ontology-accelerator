# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The connector deploy scripts take the environment names the infra app takes.

An env name becomes part of a CloudFormation stack name, which allows no underscores: each script refuses one before
any AWS call. A name with '-' is accepted, as the infra app accepts it at synth (infra/lib/context.ts), with the same
warning: this environment's grants match its resources by name, ``{prefix}-{env}-*``, so ``dev``'s also match an
environment named ``dev-x``. A fake ``aws`` first on ``PATH`` records the calls, and every deploy tool is a stub that
fails loudly.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_CONNECTOR_SCRIPTS = ["deploy-example-connector.sh", "deploy-managed-databricks-connector.sh"]
_POISONED_TOOLS = ["cdk", "docker", "finch", "java", "make", "mvn", "node", "npm", "npx", "pnpm"]


def _run(tmp_path: Path, script: str, env_name: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "aws-calls.log"
    (bin_dir / "aws").write_text(f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> '{calls}'\nexit 254\n", encoding="utf-8")
    for tool in _POISONED_TOOLS:
        (bin_dir / tool).write_text(f"#!/bin/bash\necho 'poisoned {tool}' >&2\nexit 99\n", encoding="utf-8")
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    run = subprocess.run(
        ["/bin/bash", str(_SCRIPTS / script), env_name],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "AWS_REGION": "us-west-2"},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return run, calls


@pytest.mark.parametrize("script", _CONNECTOR_SCRIPTS)
@pytest.mark.parametrize("env_name", ["dev_2", "dev.x", "dev x"])
def test_a_connector_script_refuses_an_env_name_no_stack_name_takes_before_any_aws_call(
    tmp_path: Path, script: str, env_name: str
) -> None:
    run, calls = _run(tmp_path, script, env_name)
    assert run.returncode != 0
    assert "env must be letters, digits and hyphens" in run.stderr
    assert not calls.exists(), f"{script} called aws before refusing {env_name!r}"


@pytest.mark.parametrize("script", _CONNECTOR_SCRIPTS)
@pytest.mark.parametrize("env_name", ["dev", "beta", "staging2"])
def test_a_connector_script_takes_an_env_name_the_infra_app_takes(tmp_path: Path, script: str, env_name: str) -> None:
    run, _ = _run(tmp_path, script, env_name)
    assert "env must be letters" not in run.stderr
    assert "contains '-'" not in run.stderr


@pytest.mark.parametrize("script", _CONNECTOR_SCRIPTS)
@pytest.mark.parametrize("env_name", ["dev-x", "my-env"])
def test_a_connector_script_takes_an_env_name_with_a_hyphen_and_warns(
    tmp_path: Path, script: str, env_name: str
) -> None:
    run, _ = _run(tmp_path, script, env_name)
    assert "env must be letters" not in run.stderr
    assert f"WARNING: env '{env_name}' contains '-'" in run.stderr
