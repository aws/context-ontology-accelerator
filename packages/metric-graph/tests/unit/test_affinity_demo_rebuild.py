# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rebuilding the affinity demo writes the committed files byte for byte, under any hash seed.

DEMO.md tells a user to rebuild the data with build.py. Each rebuild here runs in its own interpreter with a different
PYTHONHASHSEED, into an empty folder, and every file it writes must equal the committed one. (The context-manager
fixture that copies graph.nt is checked against it by that package's own graph tests.)
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

AFFINITY = Path(__file__).resolve().parents[2] / "demo" / "affinity"


def _rebuild(out: Path, seed: str) -> dict[str, bytes]:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    subprocess.run([sys.executable, str(AFFINITY / "build.py"), str(out)], check=True, env=env, timeout=120)
    return {str(path.relative_to(out)): path.read_bytes() for path in sorted(out.rglob("*")) if path.is_file()}


@pytest.mark.parametrize("seed", ["1", "2"])
def test_a_rebuild_writes_the_committed_files(tmp_path: Path, seed: str) -> None:
    written = _rebuild(tmp_path, seed)
    assert "graph.nt" in written
    assert {name: content == (AFFINITY / name).read_bytes() for name, content in written.items()} == {
        name: True for name in written
    }
