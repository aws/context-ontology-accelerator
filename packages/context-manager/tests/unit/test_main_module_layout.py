# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Guard: the serve entrypoint's ``if __name__ == "__main__"`` block must be last.

The runtime runs ``main.py`` as a script, so ``app.run()`` blocks there — anything defined
after it never executes and fails at request time with a NameError ("Initialization
failed" on every call). Importing the module in tests runs the whole file, so only a
layout check can catch it.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_main_guard_is_the_last_top_level_statement() -> None:
    src = Path(__file__).resolve().parents[2] / "src" / "coa_serve" / "main.py"
    body = ast.parse(src.read_text()).body
    guards = [i for i, node in enumerate(body) if isinstance(node, ast.If) and "__main__" in ast.unparse(node.test)]
    assert guards, "expected an `if __name__ == '__main__'` block"
    assert guards[-1] == len(body) - 1, "nothing may follow the __main__ block (it never runs under app.run())"
