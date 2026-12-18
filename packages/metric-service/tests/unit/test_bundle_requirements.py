# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The metric Lambda bundle ships sqlglot no older than main's, pinned to the version its lock installs.

requirements.txt is what the CDK bundle installs, through requirements.lock.txt. Main's bundle ships sqlglot 30.26.0;
the bundle never goes back from it. The bundle's version differs from the one uv.lock gives the tests (and Serve), so
CI also runs the metric-service and context-manager suites on the bundle's version:
under 30.24.0 the measure shape guard once refused the grouped (GROUPING SETS) statement, so a count by DMA answered
final_query_shape on the deployed stack only.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[4]
PACKAGE = REPO / "packages" / "metric-service"
MAIN_BUNDLED = (30, 26, 0)


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def _locked() -> str:
    (version,) = re.findall(r"^sqlglot==([\w.]+) \\$", (PACKAGE / "requirements.lock.txt").read_text(), re.M)
    return version


def test_the_bundle_pins_sqlglot_to_the_version_its_lock_installs() -> None:
    pins = re.findall(r"^sqlglot\s*([=<>!~]=?)\s*([\w.]+)\s*$", (PACKAGE / "requirements.txt").read_text(), re.M)
    assert pins == [("==", _locked())], pins


def test_the_bundle_ships_sqlglot_no_older_than_main_s() -> None:
    assert _version(_locked()) >= MAIN_BUNDLED, _locked()


def test_evaluate_metrics_imports_without_the_shacl_runtime() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "sys.modules['pyshacl'] = None\n"
            "sys.modules['re2'] = None\n"
            "from coa_metrics.api.evaluate_metrics import handler\n"
            "assert callable(handler)\n",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _uv_locked(name: str) -> str:
    lock = tomllib.loads((REPO / "uv.lock").read_text())
    versions = {p["version"] for p in lock["package"] if p["name"] == name}
    assert len(versions) == 1, versions
    return versions.pop()


def test_the_bundle_pins_sqlglot_to_the_locked_version() -> None:
    pins = re.findall(r"^sqlglot\s*([=<>!~]=?)\s*([\w.]+)\s*$", (PACKAGE / "requirements.txt").read_text(), re.M)
    assert pins == [("==", _uv_locked("sqlglot"))], pins
