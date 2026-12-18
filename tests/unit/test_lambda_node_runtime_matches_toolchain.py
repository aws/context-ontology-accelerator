# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every Node.js Lambda COA defines runs on the Node major the toolchain pins.

Lambda deprecates a Node runtime and then refuses to create or update functions on it, so a
construct left on an older runtime fails the deploy that touches it. The toolchain's pin in
`.mise.toml` is the single source: the CDK functions (`lambda.Runtime.NODEJS_<n>_X`, including
the CloudFront Lambda@Edge ones) and the Terraform functions (`runtime = "nodejs<n>.x"`) must
use the same major. Functions that aws-cdk-lib itself creates (custom-resource providers) pick
their own runtime and are not COA's to pin, so this reads COA's sources, not the synthesized
templates.

The public mirror does not ship terraform/, so with COA_PUBLIC_MIRROR=1 its half skips; anywhere
else its absence is a failure.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

_CDK_RUNTIME = re.compile(r"Runtime\.NODEJS_(\d+)_X")
_TF_RUNTIME = re.compile(r"""\bruntime\s*=\s*"nodejs(\d+)\.x\"""")
_CDK_SOURCES = ("infra/lib", "infra/bin")


def _pinned_major() -> int:
    match = re.search(r'^node\s*=\s*"(\d+)\.', (ROOT / ".mise.toml").read_text(encoding="utf-8"), re.MULTILINE)
    assert match, ".mise.toml pins no node version"
    return int(match.group(1))


def _uses(paths: list[Path], pattern: re.Pattern[str]) -> list[tuple[str, int, int]]:
    found = []
    for path in paths:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            found += [(str(path.relative_to(ROOT)), number, int(m.group(1))) for m in pattern.finditer(line)]
    return found


def _stale(found: list[tuple[str, int, int]]) -> list[str]:
    major = _pinned_major()
    return [f"{path}:{line} uses Node {used}, not {major}" for path, line, used in found if used != major]


def test_every_cdk_node_lambda_uses_the_pinned_node_major() -> None:
    sources = [p for d in _CDK_SOURCES for p in (ROOT / d).rglob("*.ts")]
    found = _uses(sources, _CDK_RUNTIME)
    assert found, "no lambda.Runtime.NODEJS_<n>_X found under infra/lib or infra/bin"
    assert _stale(found) == []


def test_every_terraform_node_lambda_uses_the_pinned_node_major() -> None:
    root = ROOT / "terraform"
    if not root.is_dir():
        if os.environ.get("COA_PUBLIC_MIRROR") == "1":
            pytest.skip("terraform/ is not published to the public mirror")
        pytest.fail("terraform/ is missing, and COA_PUBLIC_MIRROR=1 is not set", pytrace=False)
    sources = [p for p in root.rglob("*.tf") if ".terraform" not in p.parts]
    found = _uses(sources, _TF_RUNTIME)
    assert found, 'no runtime = "nodejs<n>.x" found under terraform/'
    assert _stale(found) == []


def test_a_stale_runtime_is_reported_with_its_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "stack.ts"
    source.write_text("runtime: lambda.Runtime.NODEJS_20_X,\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    (tmp_path / ".mise.toml").write_text('[tools]\nnode = "24.24.0"\n', encoding="utf-8")
    assert _stale(_uses([source], _CDK_RUNTIME)) == ["stack.ts:1 uses Node 20, not 24"]
