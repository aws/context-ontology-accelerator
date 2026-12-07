# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit collection does not require an optional local-store engine."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_unit_suite_collects_when_pyoxigraph_is_unavailable() -> None:
    script = """
from __future__ import annotations
import importlib.abc
import sys
import pytest

class MissingLocalStore(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname: str, *args: object) -> None:
        if fullname == "pyoxigraph" or fullname.startswith("pyoxigraph."):
            raise ModuleNotFoundError("Optional local-store engine unavailable", name=fullname)
        return None

sys.meta_path.insert(0, MissingLocalStore())
raise SystemExit(pytest.main([sys.argv[1], "--collect-only", "-q"]))
"""
    unit_directory = Path(__file__).resolve().parent
    result = subprocess.run(
        [sys.executable, "-c", script, str(unit_directory)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "tests collected" in result.stdout
