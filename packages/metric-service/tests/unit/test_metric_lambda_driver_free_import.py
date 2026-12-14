# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The metric API Lambda imports without the serve-only database drivers.

The Lambda bundle installs ``requirements.lock.txt``, which carries no ``aiomysql``, ``pytds``, ``asyncpg``,
``retryhttp`` or Databricks client: they belong to the serve runtime and the export worker. ``evaluate_metrics`` imports
``coa_serve.clients.composite_executor`` and with it every ``db_adapters`` module, so an adapter that imports its
driver at the top of the module stops the whole handler at INIT (``Runtime.ImportModuleError``), as one did for
``aiomysql``. Each driver must be imported where it is used.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.unit

SERVE_ONLY_DRIVERS = ("aiomysql", "pytds", "asyncpg", "databricks", "pyarrow", "retryhttp")


def test_the_handler_imports_with_every_serve_only_driver_missing() -> None:
    script = textwrap.dedent(
        f"""
        import sys
        for name in {SERVE_ONLY_DRIVERS!r}:
            sys.modules[name] = None  # an import of it raises ImportError, as in the Lambda bundle
        import coa_metrics.api.metric_api_handler  # noqa: F401
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr[-2000:]
