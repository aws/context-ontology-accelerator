# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Members/count compile text is byte-identical to the base commit; measure reads never touch that path."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coa_metric_graph.compiler import compile_request

ROOT = Path(__file__).resolve().parents[2]
_GOLDEN_FILE = ROOT / "tests" / "fixtures" / "members_count_golden.json"
if not _GOLDEN_FILE.exists():  # tests/fixtures is not in the public mirror
    pytest.skip(f"{_GOLDEN_FILE.name} is not in this checkout", allow_module_level=True)
GOLDEN = json.loads(_GOLDEN_FILE.read_text())


@pytest.mark.parametrize("name", sorted(GOLDEN["queries"]))
def test_members_and_count_queries_are_byte_identical_to_the_base_commit(name: str) -> None:
    query = compile_request(
        ROOT / "examples" / "metrics.yaml", ROOT / "examples" / "source-policy.json", GOLDEN["requests"][name]
    ).query
    assert query == GOLDEN["queries"][name]
    assert "EXISTS" not in query and "UNION" not in query
