# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every strict xfail in the owned test trees names the exception it expects.

A strict xfail without ``raises=`` also passes as "expected to fail" on an ImportError, a TypeError or a fixture
error, so a broken test hides as the open finding it pins.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[4]
OWNED = [ROOT / "packages" / "metric-service" / "tests", ROOT / "libs" / "common" / "tests"]


def _is_strict_xfail(node: ast.Call) -> bool:
    name = node.func.attr if isinstance(node.func, ast.Attribute) else ""
    strict = [k.value for k in node.keywords if k.arg == "strict"]
    return name == "xfail" and any(isinstance(v, ast.Constant) and v.value is True for v in strict)


def _unnamed() -> list[str]:
    found = []
    for path in sorted(p for tree in OWNED for p in tree.rglob("test_*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            named = isinstance(node, ast.Call) and any(k.arg == "raises" for k in node.keywords)
            if isinstance(node, ast.Call) and _is_strict_xfail(node) and not named:
                found.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    return found


def test_the_owned_trees_hold_strict_xfails() -> None:
    assert any(
        _is_strict_xfail(n)
        for tree in OWNED
        for p in tree.rglob("test_*.py")
        for n in ast.walk(ast.parse(p.read_text()))
        if isinstance(n, ast.Call)
    )


def test_every_strict_xfail_names_raises() -> None:
    assert _unnamed() == []
