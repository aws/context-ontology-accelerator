# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Main's metric routes load without the evaluate stack, so its imports can't take them down.

The metric Lambda bundle ships the governed-metrics code (``coa_serve``, ``coa_metric_graph``, ``rdflib``) for the
governed-metrics API and metric interchange routes. Main's routes (CRUD, validate, OSI import and export, import
jobs) must import without them, as on main: the router loads the gated routes' modules only when it serves them.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.unit

BLOCKED = ("coa_serve", "coa_metric_graph", "rdflib")
MAIN_ROUTES = ("coa_metrics.api.metric_api_handler", "coa_metrics.api.import_worker")


@pytest.mark.parametrize("module", MAIN_ROUTES)
def test_main_s_routes_import_without_the_governed_stack(module: str) -> None:
    script = textwrap.dedent(
        f"""
        import importlib, os, sys

        class Blocked:
            def find_spec(self, name, path=None, target=None):
                if name.split(".")[0] in {BLOCKED!r}:
                    raise ImportError("blocked " + name)

        sys.meta_path.insert(0, Blocked())
        os.environ.setdefault("ALLOWED_ORIGIN", "https://test.example.com")
        importlib.import_module({module!r})
        """
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
