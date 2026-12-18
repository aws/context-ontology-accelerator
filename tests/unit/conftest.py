# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the tests/unit modules."""

from __future__ import annotations

import os
import shutil

import pytest


@pytest.fixture
def _jq() -> None:
    """jq, for the tests that run a script's jq: required under CI, else a skip."""
    if shutil.which("jq") is not None:
        return
    if os.environ.get("CI"):
        pytest.fail("jq is not installed; the CI unit-test jobs install it before tests/unit (ci/merge-request.yml)")
    pytest.skip("jq is not installed")
