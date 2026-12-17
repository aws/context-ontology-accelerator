# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The MCP metric write tools are a deploy-time opt-in, spelled the same in every deploy path.

CDK context ``mcp_metric_write_tools`` (default false), the Terraform mcp root's variable of the same name (default
false) and ``SCL_MCP_METRIC_WRITE_TOOLS`` for ``deploy.sh`` all end in ``MCP_METRIC_WRITE_TOOLS_ENABLED=true`` on the
runtime, and only when on. ``deploy.sh`` runs from a copy with fake ``aws`` and ``pnpm``; nothing here reaches AWS.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_ENV = "MCP_METRIC_WRITE_TOOLS_ENABLED"

_FAKE_PNPM = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_PNPM_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
"""

_FAKE_AWS = """#!/usr/bin/env bash
echo "An error occurred (ValidationError): Stack does not exist" >&2
exit 254
"""


def test_the_cdk_reads_the_flag_off_by_default_and_sets_the_env_only_when_on() -> None:
    stack = (_ROOT / "infra/lib/stacks/services/mcp-stack.ts").read_text()
    assert re.search(r'contextFlag\(\s*this\.node,\s*"mcp_metric_write_tools",\s*false,?\s*\)', stack)
    assert re.search(rf'\.\.\.\(metricWriteTools && \{{ {_ENV}: "true" \}}\)', stack)


@pytest.mark.skipif(
    os.environ.get("COA_PUBLIC_MIRROR") == "1" and not (_ROOT / "terraform").is_dir(),
    reason="terraform/ is not published to the public mirror (.npmignore)",
)
def test_terraform_declares_the_same_variable_and_sets_the_env_only_when_on() -> None:
    variables = (_ROOT / "terraform/mcp/variables.tf").read_text()
    block = re.search(r'variable "mcp_metric_write_tools" \{(.*?)\n\}', variables, re.S)
    assert block, "terraform/mcp has no mcp_metric_write_tools variable"
    assert re.search(r"type\s*=\s*bool", block.group(1)) and re.search(r"default\s*=\s*false", block.group(1))
    main = (_ROOT / "terraform/mcp/main.tf").read_text()
    assert re.search(rf'var\.mcp_metric_write_tools \? \{{ {_ENV} = "true" \}} : \{{\}}', main)
    assert main.count(_ENV) == 1


def test_the_server_reads_the_env_the_stacks_set() -> None:
    config = (_ROOT / "packages/mcp-server/src/coa_mcp/config.py").read_text()
    assert f'METRIC_WRITE_TOOLS_ENV = "{_ENV}"' in config


def _deploy(tmp_path: Path, **env_overrides: str) -> dict[str, list[str]]:
    """Run deploy.sh and return the argv of its ``cdk synth`` and ``cdk deploy`` calls."""
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(_ROOT / "scripts" / "deploy.sh", scripts / "deploy.sh")
    shutil.copytree(_ROOT / "scripts" / "lib", scripts / "lib")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for path, body in (
        (scripts / "check-smus-admin-principal.sh", "#!/usr/bin/env bash\nexit 0\n"),
        (scripts / "preflight-deploy.sh", "#!/usr/bin/env bash\nexit 0\n"),
        (bin_dir / "pnpm", _FAKE_PNPM),
        (bin_dir / "aws", _FAKE_AWS),
    ):
        path.write_text(body)
        path.chmod(0o755)
    pnpm_log = tmp_path / "pnpm.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_PNPM_LOG": str(pnpm_log),
            "CDK_DOCKER": "docker",
            **env_overrides,
        }
    )
    result = subprocess.run(
        ["bash", str(scripts / "deploy.sh"), "dev"], env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in pnpm_log.read_text().splitlines()]
    cdk = {argv[argv.index("cdk") + 1]: argv for argv in calls if "cdk" in argv}
    assert set(cdk) == {"synth", "deploy"}, calls
    return cdk


def _write_tools_context(argv: list[str]) -> list[str]:
    context = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--context"]
    return [c for c in context if c.startswith("mcp_metric_write_tools")]


def test_unset_passes_nothing_so_the_stack_default_off_applies(tmp_path: Path) -> None:
    for argv in _deploy(tmp_path).values():
        assert _write_tools_context(argv) == []


@pytest.mark.parametrize("value", ["true", "false"])
def test_the_setting_reaches_synth_and_deploy(tmp_path: Path, value: str) -> None:
    for argv in _deploy(tmp_path, SCL_MCP_METRIC_WRITE_TOOLS=value).values():
        assert _write_tools_context(argv) == [f"mcp_metric_write_tools={value}"]
