# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The client-contract freshness check finds the client repositories only through the environment (scrub).

No default points into a workspace layout: without DEMO_UI_REPO and NL_FRONTEND_REPO the freshness test skips, and
check_fresh.sh and capture.sh refuse before touching any repository, naming the variable to set.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from .client_contract_repos import client_repos

pytestmark = pytest.mark.unit

CONTRACT = Path(__file__).resolve().parent / "fixtures" / "client_contract"


def test_the_client_repositories_come_only_from_the_environment() -> None:
    assert client_repos({}) is None
    assert client_repos({"DEMO_UI_REPO": "/a"}) is None
    assert client_repos({"DEMO_UI_REPO": "/a", "NL_FRONTEND_REPO": "/b"}) == (Path("/a"), Path("/b"))


def _bare_path(tmp_path: Path) -> str:
    """A PATH with bash and the few tools the scripts need before their first repository call, but no git."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("bash", "dirname", "mktemp", "rm", "python3"):
        found = next((Path(d) / tool for d in os.environ["PATH"].split(":") if (Path(d) / tool).exists()), None)
        if found:
            (bin_dir / tool).symlink_to(found)
    return str(bin_dir)


@pytest.mark.parametrize(
    ("script", "args", "variable"),
    [
        ("check_fresh.sh", [], "DEMO_UI_REPO"),
        ("capture.sh", ["HEAD", "HEAD", "/tmp/unused"], "DEMO_UI_REPO"),
    ],
)
def test_the_scripts_refuse_without_their_repositories(
    tmp_path: Path, script: str, args: list[str], variable: str
) -> None:
    run = subprocess.run(
        ["bash", str(CONTRACT / script), *args],
        env={"PATH": _bare_path(tmp_path), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (run.returncode, variable in run.stderr) == (2, True), run.stdout + run.stderr
