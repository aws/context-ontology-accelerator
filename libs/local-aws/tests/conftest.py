# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Isolate the lane's own tests from the shell: no ambient credentials, profiles, proxies or endpoints."""

from __future__ import annotations

import os

import pytest
from coa_local_aws.lane import _AMBIENT, LOOPBACK_NO_PROXY


@pytest.fixture(autouse=True)
def _clean_shell(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """For unit tests only: the integ tests here run inside the lane and need the env it set."""
    if request.node.get_closest_marker("unit") is None:
        return
    for name in {*_AMBIENT, *(key for key in os.environ if key.startswith("AWS_"))}:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", LOOPBACK_NO_PROXY)
    monkeypatch.setenv("no_proxy", LOOPBACK_NO_PROXY)
