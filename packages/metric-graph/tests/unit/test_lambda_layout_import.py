# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The deployed modules import from a Lambda layout, /var/task/coa_metric_graph.

The bundle is laid out at the same depth (/tmp/<root>/coa_metric_graph: four parents, like /var/task/...), with
coa_common installed beside it (the checkout's source, its boto3-dependent package __init__ replaced by an empty one,
as the venv has no boto3). The deployed entry point must import there; and without coa_common,
the import must say why instead of raising IndexError.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

PROTOTYPE = Path(__file__).resolve().parents[2] / "src" / "coa_metric_graph"
COMMON = Path(__file__).resolve().parents[4] / "libs" / "common" / "src" / "coa_common"


@pytest.fixture
def bundle() -> Iterator[Path]:
    if Path("/tmp").resolve() != Path("/tmp"):
        # macOS: /tmp is a link to /private/tmp, one level deeper than /var/task, so no bundle here has the
        # Lambda layout's depth. Linux CI runs it.
        pytest.skip("/tmp is not at the filesystem root here, so the Lambda layout's depth cannot be reproduced")
    root = Path(tempfile.mkdtemp(prefix="coa-layout-", dir="/tmp"))
    try:
        shutil.copytree(PROTOTYPE, root / "coa_metric_graph", ignore=shutil.ignore_patterns("__pycache__"))
        assert len((root / "coa_metric_graph" / "shared_options.py").resolve().parents) == 4
        yield root
    finally:
        shutil.rmtree(root)


HIDE_INSTALLED_COMMON = """
import importlib.machinery, sys
class HideInstalledCommon:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] != "coa_common":
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path or sys.path[:1])
        if spec is None:
            raise ModuleNotFoundError(f"No module named {name!r}", name="coa_common")
        return spec
sys.meta_path.insert(0, HideInstalledCommon())
"""


def imported(root: Path, modules: str) -> subprocess.CompletedProcess[str]:
    """Import in a fresh interpreter that sees coa_common only if the layout has it, as a Lambda does.

    The test environment installs coa_common (a workspace member), so the installed copy is hidden.
    """
    code = f"import sys; sys.path[:0] = [{str(root)!r}]\n{HIDE_INSTALLED_COMMON}\nimport {modules}; print('imported')"
    return subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=120, cwd=root)


def test_the_deployed_modules_import_from_a_lambda_layout(bundle: Path) -> None:
    shutil.copytree(COMMON, bundle / "coa_common", ignore=shutil.ignore_patterns("__pycache__"))
    (bundle / "coa_common" / "__init__.py").write_text("")
    result = imported(bundle, "coa_metric_graph.deployed")
    assert result.returncode == 0 and result.stdout.strip() == "imported", result.stderr[-2000:]


def test_without_coa_common_a_lambda_layout_says_why(bundle: Path) -> None:
    result = imported(bundle, "coa_metric_graph.deployed")
    assert result.returncode != 0
    assert "IndexError" not in result.stderr and "coa_common is not installed" in result.stderr, result.stderr[-2000:]
