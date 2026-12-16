# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every Nx target that runs ``uv run`` passes ``--no-sync``, so lint and tests work offline after ``make setup``.

A plain ``uv run`` checks the lock is fresh before every call, and for the direct-URL spaCy model that check is a
network request. ``--no-sync`` skips the sync entirely, so a target never changes the environment it runs in. CI syncs
the workspace once in the default ``before_script``; locally ``make setup`` does. A standalone project with its own
``uv.lock`` (outside the workspace) is exempt: nothing else syncs its environment, so its targets keep ``uv run
--locked``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_COA_CLI = _REPO_ROOT / "context-edition" / "coa-cli" / "project.json"
# A `uv run` whose own options (up to the next &&, ||, ; or |) do not include --no-sync.
_UV_RUN = re.compile(r"\buv\s+run\b(?![^&;|]*--no-sync)")
_SEPARATORS = re.compile(r"&&|\|\||;")


def _commands(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"command", "commands"}:
                yield from ([value] if isinstance(value, str) else [str(item) for item in value])
            else:
                yield from _commands(value)
    elif isinstance(node, list):
        for item in node:
            yield from _commands(item)


def _workspace_files(pattern: str) -> list[Path]:
    """Return tracked files matching ``pattern``, leaving out standalone projects (those with their own uv.lock)."""
    listed = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "ls-files", pattern], capture_output=True, text=True, check=True
    )
    paths = [_REPO_ROOT / path for path in listed.stdout.splitlines()]
    return [path for path in paths if not (path.parent / "uv.lock").is_file()]


def _project_files() -> list[Path]:
    """Return the workspace projects' project.json files (standalone projects with their own uv.lock excluded)."""
    return _workspace_files("*project.json")


def _package_scripts() -> list[tuple[Path, str]]:
    """Return every workspace package.json script; Nx's package-json plugin turns them into targets (infra:lint)."""
    scripts = []
    for path in _workspace_files("*package.json"):
        for command in json.loads(path.read_text(encoding="utf-8")).get("scripts", {}).values():
            scripts.append((path, str(command)))
    return scripts


def _require_coa_cli() -> None:
    """Skip on the public mirror, which does not ship context-edition/; anywhere else its absence is a failure."""
    if _COA_CLI.is_file():
        return
    if os.environ.get("COA_PUBLIC_MIRROR") == "1":
        pytest.skip("context-edition/ is not published to the public mirror")
    pytest.fail(f"{_COA_CLI.relative_to(_REPO_ROOT)} is missing, and COA_PUBLIC_MIRROR=1 is not set", pytrace=False)


def test_standalone_projects_are_exempt() -> None:
    _require_coa_cli()
    assert _COA_CLI not in _project_files()


def test_standalone_projects_keep_uv_run_locked() -> None:
    _require_coa_cli()
    commands = list(_commands(json.loads(_COA_CLI.read_text(encoding="utf-8"))))
    runs = [segment for command in commands for segment in _SEPARATORS.split(command) if "uv run" in segment]
    assert runs
    assert all("--locked" in run and "--no-sync" not in run for run in runs)


def test_project_files_with_uv_commands_are_found() -> None:
    uses_uv = [path for path in _project_files() if "uv run" in path.read_text(encoding="utf-8")]
    assert len(uses_uv) >= 10


@pytest.mark.parametrize(
    "command",
    [
        "uv run ruff check .",
        "cd x && uv run pytest",
        "uv run --directory a mypy",
        "uv  run ruff",
        "uv run --no-sync a; uv run b",
        "uv run --no-sync a || uv run b",
    ],
)
def test_the_pattern_catches_a_syncing_uv_run(command: str) -> None:
    assert _UV_RUN.search(command)


@pytest.mark.parametrize(
    "command",
    [
        "uv run --no-sync ruff check . && cd x && uv run --no-sync pytest",
        "uv run --directory x --no-sync ruff",
        "uv run -q --no-sync x",
    ],
)
def test_the_pattern_allows_no_sync(command: str) -> None:
    assert not _UV_RUN.search(command)


def test_every_nx_uv_run_passes_no_sync() -> None:
    commands = [
        (path, command)
        for path in _project_files()
        for command in _commands(json.loads(path.read_text(encoding="utf-8")))
    ]
    offenders = [
        f"{path.relative_to(_REPO_ROOT)}: {command}"
        for path, command in commands + _package_scripts()
        if _UV_RUN.search(command)
    ]
    assert offenders == []
