# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""coa_metric_graph ships a py.typed marker, so code that imports it is type-checked against it.

The workspace installs coa_metric_graph like any other package. Without the PEP 561 marker mypy reads every import
of it as import-untyped, and the usual ``# type: ignore[import-untyped]`` then also hides an import of a submodule
that does not exist. With the marker such an import is import-not-found, which that ignore does not cover.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "packages" / "metric-graph"


def test_the_package_has_a_py_typed_marker_and_ships_it() -> None:
    assert (PACKAGE / "src" / "coa_metric_graph" / "py.typed").is_file()
    project = tomllib.loads((PACKAGE / "pyproject.toml").read_text(encoding="utf-8"))
    assert "py.typed" in project["tool"]["setuptools"]["package-data"]["coa_metric_graph"]


def test_an_import_of_a_missing_submodule_fails_type_checking(tmp_path: Path) -> None:
    """Installed as a site package (a .pth entry, as an editable install is), never as a MYPYPATH source."""
    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
    python = venv / "bin" / "python"
    site = subprocess.run(
        [str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.strip()
    Path(site, "coa_metric_graph_src.pth").write_text(f"{PACKAGE / 'src'}\n", encoding="utf-8")
    probe = tmp_path / "probe.py"
    probe.write_text(
        "from coa_metric_graph.no_such_module import anything  # type: ignore[import-untyped]\n\nprint(anything)\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            "--no-incremental",
            "--cache-dir=/dev/null",
            f"--python-executable={python}",
            str(probe),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=tmp_path,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "import-not-found" in result.stdout, result.stdout
