# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A contributor finds every package in the README's tree and the package guide, and the design notes' links resolve.

A package under packages/ that neither lists can't be found by a new contributor. A design note's relative link to a
renamed or missing note sends its reader nowhere.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = sorted(path.name for path in (ROOT / "packages").iterdir() if (path / "README.md").is_file())
GUIDE = ROOT / "external-docs" / "content" / "package-guide.md"
DESIGN_NOTES = ROOT / "internal-docs" / "low-level-designs"
# The template's links are placeholders for the note written from it.
TEMPLATE = "TEMPLATE-lld.md"
RELATIVE_LINK = re.compile(r"\]\((?!https?:|mailto:|#)([^)\s]+)\)")


def _readme_tree() -> str:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    return text[text.index("## Repository Structure") :].split("\n## ", 1)[0]


@pytest.mark.parametrize("package", PACKAGES)
def test_the_readme_tree_lists_the_package(package: str) -> None:
    assert f"── {package}/" in _readme_tree()


@pytest.mark.parametrize("package", PACKAGES)
def test_the_package_guide_lists_the_package(package: str) -> None:
    assert re.search(rf"^\| `{re.escape(package)}` +\|", GUIDE.read_text(encoding="utf-8"), re.MULTILINE)


def test_every_relative_link_in_a_design_note_resolves() -> None:
    dead = [
        f"{note.relative_to(ROOT)}: {target}"
        for note in sorted(DESIGN_NOTES.glob("*.md"))
        if note.name != TEMPLATE
        for target in (m.group(1).split("#")[0] for m in RELATIVE_LINK.finditer(note.read_text(encoding="utf-8")))
        if target and not (note.parent / target).exists()
    ]
    assert dead == []
