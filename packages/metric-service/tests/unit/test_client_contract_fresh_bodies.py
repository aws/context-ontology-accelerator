# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The freshness check never passes on hollow bodies.

``check_fresh.sh`` compares the frozen client bodies with a fresh capture. Equal but empty (a capture that built
nothing, a fixture recaptured from it) is not fresh: no client body, or an empty one, fails the check.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

COMPARE = Path(__file__).resolve().parent / "fixtures" / "client_contract" / "compare_bodies.py"
DEMO = {"2_one_condition": '{"entity": "user"}'}
NL = {"a3-003": {"body": {"entity": "user"}, "prompt": "p"}}


def _compare(tmp_path: Path, demo: dict[str, Any], nl: dict[str, Any]) -> int:
    for side in ("fixtures", "captured"):
        (tmp_path / side).mkdir()
        for name, client, bodies in (("demo_ui.json", "demo", demo), ("nl_frontend.json", "nl", nl)):
            (tmp_path / side / name).write_text(json.dumps({"client": client, "head": "h", "bodies": bodies}))
    run = subprocess.run([sys.executable, "-I", str(COMPARE), str(tmp_path / "fixtures"), str(tmp_path / "captured")])
    return run.returncode


def test_equal_non_empty_bodies_are_fresh(tmp_path: Path) -> None:
    assert _compare(tmp_path, DEMO, NL) == 0


@pytest.mark.parametrize(
    ("demo", "nl"),
    [({}, NL), (DEMO, {}), ({"2_one_condition": ""}, NL), (DEMO, {"a3-003": {}})],
    ids=["no-demo-body", "no-nl-body", "empty-demo-body", "empty-nl-body"],
)
def test_hollow_bodies_are_not_fresh(tmp_path: Path, demo: dict[str, Any], nl: dict[str, Any]) -> None:
    assert _compare(tmp_path, demo, nl) == 1
