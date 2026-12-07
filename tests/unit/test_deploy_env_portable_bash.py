# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``infra/scripts/deploy-env.sh synth`` runs on the bash 3.2 that macOS ships, which has no ``mapfile``.

The deploy scripts state they run on macOS's bash 3.2. The test hides the ``mapfile``/``readarray`` builtins
(``BASH_ENV`` runs ``enable -n`` before the script) and checks that synth still hands cdk every context value as
``-c key=value``, with a stub ``npx``.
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


def _synth(tmp_path: Path, context: dict[str, object]) -> subprocess.CompletedProcess[str]:
    (tmp_path / "npx").write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@"\n')
    (tmp_path / "npx").chmod(0o755)
    # No network stack deployed yet, so the VPC CIDR guard has nothing to compare.
    (tmp_path / "aws").write_text('#!/usr/bin/env bash\necho "Stack with id x does not exist" >&2\nexit 254\n')
    (tmp_path / "aws").chmod(0o755)
    (tmp_path / "no-mapfile.sh").write_text("enable -n mapfile readarray\n")
    (tmp_path / "context.json").write_text(json.dumps(context))
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "BASH_ENV": str(tmp_path / "no-mapfile.sh"),
        "COA_DEPLOY_PROFILE": "p",
        "COA_DEPLOY_REGION": "us-east-1",
        "COA_DEPLOY_CONTEXT": str(tmp_path / "context.json"),
    }
    return subprocess.run(
        ["bash", str(_SCRIPT), "synth", str(tmp_path / "out")], capture_output=True, text=True, env=env, check=False
    )


def test_synth_passes_every_context_value_without_mapfile(tmp_path: Path) -> None:
    result = _synth(tmp_path, {"env": "coa-dev", "serve": True, "max": 3})
    assert result.returncode == 0, result.stderr
    args = result.stdout.splitlines()
    for pair in ("env=coa-dev", "serve=true", "max=3"):
        assert args[args.index(pair) - 1] == "-c", args


def test_synth_with_an_empty_context_passes_none(tmp_path: Path) -> None:
    result = _synth(tmp_path, {})
    assert result.returncode == 0, result.stderr
    assert "-c" not in result.stdout.splitlines()
