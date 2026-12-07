# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The repository checks skip on the public mirror, and only there; anywhere else what they guard must be present.

The mirror ships tests/unit but not .npmignore (npm pack always leaves it out), ci/ or the git history, and its CI
runs ``pytest tests/unit`` with COA_PUBLIC_MIRROR=1. With that marker a check that reads one of those skips. Without
it the same absence fails: an internal change that deletes .npmignore must not turn the publication check green.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
CHECKS = (
    "tests/unit/test_published_docs.py",
    "tests/unit/test_python_packages_run_in_ci.py",
)

if not (ROOT / ".git").exists():
    if os.environ.get("COA_PUBLIC_MIRROR") == "1":
        pytest.skip("no git checkout to build a mirror-shaped copy from (public mirror)", allow_module_level=True)
    pytest.fail("no git checkout to build a mirror-shaped copy from, and COA_PUBLIC_MIRROR=1 is not set", pytrace=False)


def _mirror_shaped(target: Path) -> Path:
    """The tracked files as they stand in this checkout, without .npmignore, ci/ and the git history, as the mirror
    has them. The working tree, not HEAD, so a change under test is the one checked."""
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], check=True, capture_output=True).stdout
    for name in listed.decode().split("\0"):
        if not name or name == ".npmignore" or name.startswith("ci/") or not (ROOT / name).is_file():
            continue
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target / name)
    return target


def _run_checks(copy: Path, *, marker: bool) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "COA_PUBLIC_MIRROR"}
    if marker:
        env["COA_PUBLIC_MIRROR"] = "1"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-rsfE",
            "--continue-on-collection-errors",
            *CHECKS,
        ],
        cwd=copy,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_repository_checks_skip_on_a_mirror_shaped_copy(tmp_path: Path) -> None:
    mirror = _mirror_shaped(tmp_path / "mirror")
    run = _run_checks(mirror, marker=True)
    summary = run.stdout.strip().splitlines()[-1]
    assert run.returncode == 0 and "failed" not in summary and "error" not in summary, run.stdout
    # The checks that read .npmignore, the git history or ci/ skip; the package checks still run.
    for reason in ("published_docs.py", "python_packages_run_in_ci.py"):
        assert any(line.startswith("SKIPPED") and reason in line for line in run.stdout.splitlines()), run.stdout


def test_without_the_mirror_marker_the_same_copy_fails_each_check(tmp_path: Path) -> None:
    run = _run_checks(_mirror_shaped(tmp_path / "mirror"), marker=False)
    assert run.returncode != 0, run.stdout
    for check in CHECKS:
        assert any(check in line and line.startswith(("ERROR", "FAILED")) for line in run.stdout.splitlines()), (
            run.stdout
        )


def _env_of(workflow: Path) -> dict[str, str]:
    return {str(k): str(v) for k, v in (yaml.safe_load(workflow.read_text(encoding="utf-8")).get("env") or {}).items()}


def test_only_the_public_mirror_s_workflow_sets_the_marker() -> None:
    assert _env_of(ROOT / ".github" / "workflows" / "pr.yml").get("COA_PUBLIC_MIRROR") == "1"
    if os.environ.get("COA_PUBLIC_MIRROR") == "1" and not (ROOT / ".gitlab-ci.yml").exists():
        pytest.skip("the internal pipeline files are not on the public mirror (its .npmignore never ships them)")
    internal = [ROOT / ".gitlab-ci.yml", *sorted((ROOT / "ci").glob("*.yml"))]
    assert [path.name for path in internal if "COA_PUBLIC_MIRROR" in path.read_text(encoding="utf-8")] == []


def test_the_marker_test_runs_clean_on_a_mirror_checkout(tmp_path: Path) -> None:
    """The mirror's CI checks out with git, so this module runs there too, on a tree without the internal pipeline.

    The mirror's .npmignore allowlist never ships .gitlab-ci.yml (or ci/), so the marker test must not read it there.
    """
    mirror = _mirror_shaped(tmp_path / "mirror")
    (mirror / ".gitlab-ci.yml").unlink(missing_ok=True)  # absent already where this runs on the mirror
    subprocess.run(["git", "init", "-q", str(mirror)], check=True)
    env = {**os.environ, "COA_PUBLIC_MIRROR": "1"}
    target = f"{Path(__file__).relative_to(ROOT)}::test_only_the_public_mirror_s_workflow_sets_the_marker"
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rsfE", target],
        cwd=mirror,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
