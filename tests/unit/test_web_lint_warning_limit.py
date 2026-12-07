# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The console's lint fails on an eslint warning, not only an error.

Without a warning limit, a rule set to "warn" (react-hooks/exhaustive-deps, an unused eslint-disable directive)
never fails the merge-request lint, so it can't hold the code to it.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


def test_the_web_app_lint_allows_no_eslint_warning() -> None:
    script = json.loads((ROOT / "packages" / "web-app" / "package.json").read_text(encoding="utf-8"))["scripts"]["lint"]
    eslint = next(part for part in script.split("&&") if part.strip().startswith("eslint"))
    words = shlex.split(eslint)
    assert "--max-warnings" in words and words[words.index("--max-warnings") + 1] == "0", script
