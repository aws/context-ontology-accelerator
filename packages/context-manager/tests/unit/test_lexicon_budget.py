# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 1's word lists may shrink but not grow without a ruling: a wording finding is fixed by a class rule.

``fixtures/lexicon_budget.json`` holds each lexicon file's entry count (lines neither blank nor comments), and each
tier1 module's count of words written as set, tuple or list literals of strings (``__all__`` aside). A file with more,
or one the budget doesn't list, fails here; raising a budget is a reviewed change of its own.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

TIER1 = Path(__file__).parents[2] / "src" / "coa_serve" / "tier1"
LEXICON = TIER1 / "lexicon"
_BUDGETS = json.loads((Path(__file__).parent / "fixtures" / "lexicon_budget.json").read_text())
BUDGET, CODE_BUDGET = _BUDGETS["entries"], _BUDGETS["code_words"]
_WORD = re.compile(r"[A-Za-z][A-Za-z' -]*")


def _entries(path: Path) -> int:
    lines = path.read_text(encoding="utf-8").splitlines()
    return sum(1 for line in lines if line.strip() and not line.lstrip().startswith("#"))


LISTS = [p for p in LEXICON.glob("*/*") if p.is_file() and not p.parent.name.startswith("_")]
FILES = sorted(f"{p.parent.name}/{p.name}" for p in LISTS)


def test_the_budget_lists_files_that_exist():
    assert set(BUDGET) <= set(FILES)


@pytest.mark.parametrize("name", FILES)
def test_a_lexicon_file_stays_within_its_budget(name: str):
    assert name in BUDGET, f"{name} has no budget: a new word list needs the controller's ruling"
    assert _entries(LEXICON / name) <= BUDGET[name], f"{name} grew past its budget of {BUDGET[name]} entries"


def _code_words(path: Path) -> int:
    """The words a module writes as set, tuple or list literals made only of strings, outside ``__all__``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    exported = {
        id(n)
        for a in ast.walk(tree)
        if isinstance(a, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in a.targets)
        for n in ast.walk(a.value)
    }
    return sum(
        len(node.elts)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Set, ast.Tuple, ast.List))
        and id(node) not in exported
        and node.elts
        and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str) and _WORD.fullmatch(e.value) for e in node.elts
        )
    )


MODULES = sorted(str(p.relative_to(TIER1)) for p in TIER1.rglob("*.py"))


@pytest.mark.parametrize("module", MODULES)
def test_a_tier1_modules_written_word_lists_stay_within_their_budget(module: str):
    words = _code_words(TIER1 / module)
    assert words <= CODE_BUDGET.get(module, 0), f"{module} writes {words} words in literals, past its budget"
