# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The serve Dockerfile deletes everything from ``[tool.uv.sources]`` to EOF before
``uv pip install``. Anything placed after that header — or the header text appearing
earlier, e.g. in a comment — silently drops config or dependencies from the image."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[4]
_STRIPPED = [_REPO / "packages/context-manager/pyproject.toml", _REPO / "packages/mcp-server/pyproject.toml"]
_MARKER = "[tool.uv.sources]"


@pytest.mark.parametrize("path", _STRIPPED, ids=lambda p: p.parent.name)
def test_uv_sources_is_the_last_section_and_only_mention(path: Path) -> None:
    text = path.read_text()
    if _MARKER not in text:
        return
    assert text.count(_MARKER) == 1, f"{path.name}: the sed strip matches every occurrence of {_MARKER}"
    tail = text[text.index(_MARKER) + len(_MARKER) :]
    later_sections = re.findall(r"^\[[^\]]+\]", tail, flags=re.MULTILINE)
    assert not later_sections, f"{path.name}: sections after {_MARKER} are stripped from the image: {later_sections}"


def test_direct_url_dependencies_pin_a_hash() -> None:
    text = _STRIPPED[0].read_text()
    for url in re.findall(r'@ (https://[^"]+)"', text):
        assert "#sha256=" in url, f"direct-URL dependency without a hash: {url}"
