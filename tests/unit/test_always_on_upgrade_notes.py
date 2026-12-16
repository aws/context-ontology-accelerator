# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The upgrade notes name what every deployment gains now that the governed-metrics API,
metric interchange and graph sources are always on."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_DEPLOYING = _ROOT / "external-docs" / "content" / "deploying.md"
_SERVE = _ROOT / "external-docs" / "content" / "serve.md"
_TERRAFORM = _ROOT / "terraform" / "README.md"


def _upgrading() -> str:
    text = _DEPLOYING.read_text()
    start = text.index("#### Governed metrics API and metric interchange")
    return text[start : text.index("\n#### ", start + 1)]


@pytest.mark.parametrize(
    "needle",
    [
        "lakeformation:GetDataAccess",
        "readMetric",
        "`options`",
        "graph_sources=on",
    ],
)
def test_the_upgrade_note_names(needle):
    assert needle in _upgrading()


def test_serve_docs_do_not_gate_rest_options_on_graph_sources():
    assert not re.search(r"read only with graph\s+sources", _SERVE.read_text())


@pytest.mark.skipif(
    os.environ.get("COA_PUBLIC_MIRROR") == "1" and not _TERRAFORM.exists(),
    reason="terraform/ is not published to the public mirror (.npmignore)",
)
def test_terraform_readme_names_the_removed_variables():
    text = _TERRAFORM.read_text()
    for variable in ("evaluate_api", "metric_interchange", "graph_sources"):
        assert f"`{variable}`" in text
    assert "terraform import" in text
