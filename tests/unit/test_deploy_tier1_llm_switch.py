# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Both scripts that deploy serve, deploy.sh and deploy-serve.sh, pass the Tier-1 LLM matcher switch through.

The switch is a CDK context value (``serve_tier1_llm_matcher``), and serve-stack turns the matcher on
whenever it is absent (cascade, the default). A script that deploys the serve stack without passing
``SCL_TIER1_LLM_MATCHER`` would turn a deployment's matcher back on after it was switched off, sending Tier 1
questions to the model again. CI's cdk deploy jobs pass no switch, so they deploy the default: on.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_MAPPING = (
    '[ -n "${SCL_TIER1_LLM_MATCHER:-}" ] && CONTEXT+=(--context "serve_tier1_llm_matcher=$SCL_TIER1_LLM_MATCHER")'
)


_SOURCED = re.compile(r'^source "\$\{REPO_ROOT\}/scripts/lib/([a-z0-9-]+\.sh)"$')


@pytest.mark.parametrize("script", ["deploy.sh", "deploy-serve.sh"])
def test_the_script_passes_the_switch_to_cdk(script: str) -> None:
    """The script's own lines, or those of a scripts/lib helper it sources (both build their context with one)."""
    lines = [line.strip() for line in (_SCRIPTS / script).read_text().splitlines()]
    helpers = [match.group(1) for line in lines if (match := _SOURCED.match(line))]
    lines += [line.strip() for name in helpers for line in (_SCRIPTS / "lib" / name).read_text().splitlines()]
    assert _MAPPING in lines
