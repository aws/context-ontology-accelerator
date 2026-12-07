# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The column-rename helper imports sqlglot at module top, not inside the function."""

from __future__ import annotations

import ast
import inspect

import pytest
from coa_serve.orchestrator import _with_source_column_names

pytestmark = pytest.mark.unit


def test_with_source_column_names_has_no_local_import():
    """sqlglot is a module-level import."""
    tree = ast.parse(inspect.getsource(_with_source_column_names))
    assert [n for n in ast.walk(tree) if isinstance(n, ast.Import | ast.ImportFrom)] == []
