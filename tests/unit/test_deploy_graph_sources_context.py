# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``deploy.sh`` forwards none of the retired switch variables: it warns when one is set on and
refuses to deploy when one is set off, as the CDK refuses the retired context keys.

Graph sources, the governed-metrics API and metric interchange are always on, so
``SCL_GRAPH_SOURCES``, ``SCL_EVALUATE_API``, ``SCL_METRIC_INTERCHANGE`` and the older
``SCL_SERVE_SPARQL_STRATEGY`` are no longer read. The script runs from a copy whose preflight
scripts are stubs, with fake ``aws`` and ``pnpm`` first on ``PATH``; nothing here reaches AWS or
builds anything.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_FAKE_PNPM = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_PNPM_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
"""
_FAKE_AWS = """#!/usr/bin/env bash
echo "An error occurred (ValidationError): Stack does not exist" >&2
exit 254
"""


def _run_deploy(tmp_path: Path, **env_overrides: str) -> tuple[subprocess.CompletedProcess, Path]:
    """Run deploy.sh; return its result and the log of its pnpm calls."""
    scripts = tmp_path / "repo" / "scripts"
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
    return result, pnpm_log


def _deploy(tmp_path: Path, **env_overrides: str) -> tuple[dict[str, list[str]], str]:
    """Run deploy.sh; return the argv of each of its cdk subcommand calls and its output."""
    result, pnpm_log = _run_deploy(tmp_path, **env_overrides)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in pnpm_log.read_text().splitlines()]
    return {argv[argv.index("cdk") + 1]: argv for argv in calls if "cdk" in argv}, result.stdout + result.stderr


_RETIRED = {
    "SCL_GRAPH_SOURCES": "graph sources are always on",
    "SCL_EVALUATE_API": "the governed-metrics API is always on",
    "SCL_METRIC_INTERCHANGE": "metric interchange is always on",
    "SCL_SERVE_SPARQL_STRATEGY": "graph sources are always on",
}
_RETIRED_CONTEXT = ("graph_sources=", "evaluate_api=", "metric_interchange=", "serve_sparql")


def _retired_context(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--context" and argv[i + 1].startswith(_RETIRED_CONTEXT)]


def test_unset_passes_no_retired_context_and_warns_nothing(tmp_path: Path) -> None:
    cdk, output = _deploy(tmp_path)
    assert cdk
    for argv in cdk.values():
        assert _retired_context(argv) == []
    assert "no longer read" not in output
    assert "NOTE:" not in output


@pytest.mark.parametrize(("variable", "feature"), sorted(_RETIRED.items()))
def test_a_retired_variable_is_not_forwarded_and_warns(tmp_path: Path, variable: str, feature: str) -> None:
    cdk, output = _deploy(tmp_path, **{variable: "on"})
    assert cdk
    for argv in cdk.values():
        assert _retired_context(argv) == []
    assert f"WARNING: {variable} is no longer read: {feature}." in output


@pytest.mark.parametrize("value", ["off", "false", "0", "no", " OFF "])
@pytest.mark.parametrize(("variable", "feature"), sorted(_RETIRED.items()))
def test_a_retired_variable_set_off_refuses_the_deploy(tmp_path: Path, variable: str, feature: str, value: str) -> None:
    result, pnpm_log = _run_deploy(tmp_path, **{variable: value})
    assert result.returncode != 0
    assert f"ERROR: {variable}={value} was removed: {feature}." in result.stderr
    assert not pnpm_log.exists() or not any('"cdk"' in line for line in pnpm_log.read_text().splitlines())


def test_synchronous_query_context_reaches_synth_and_deploy(tmp_path: Path) -> None:
    cdk, _ = _deploy(tmp_path, SCL_API_ENDPOINT_TYPE="REGIONAL", SCL_QUERY_INTEGRATION_TIMEOUT_S="60")
    for argv in cdk.values():
        assert "api_endpoint_type=REGIONAL" in argv
        assert "query_integration_timeout_s=60" in argv
