# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The metric Lambda bundle installs the versions every test ran on.

The bundle installs from ``packages/metric-service/requirements.txt``, while the tests and CI run the
workspace's ``uv.lock``. A package pinned exactly (``name==version``) in the requirements must be pinned at
the version the lock resolves; otherwise the deployed Lambda runs a release no test exercised.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[4]
REQUIREMENTS = ROOT / "packages" / "metric-service" / "requirements.txt"
PIN = re.compile(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==([^\s;#]+)")


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pins() -> dict[str, str]:
    lines = (line.strip() for line in REQUIREMENTS.read_text().splitlines())
    return {_canonical(m[1]): m[2] for m in map(PIN.match, lines) if m}


def _locked() -> dict[str, str]:
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    return {_canonical(p["name"]): p["version"] for p in lock["package"] if "version" in p}


# The one documented exception. The bundle lock targets manylinux2014 (scripts/relock-python-requirements.sh),
# and greenlet publishes cp312 manylinux2014 wheels only up to 3.2.5, while uv.lock resolves 3.5.1
# (manylinux_2_24/2_28 wheels only). The pair is pinned here so that any other drift, or a change to either
# version, still fails.
PLATFORM_WHEEL_EXCEPTIONS = {"greenlet": ("3.2.5", "3.5.1")}


def test_every_exact_pin_is_the_locked_version() -> None:
    locked = _locked()
    pins = _pins()
    assert pins, "requirements.txt pins nothing exactly"
    drift = {name: (pin, locked.get(name)) for name, pin in pins.items() if locked.get(name) != pin}
    assert {n: v for n, v in drift.items() if PLATFORM_WHEEL_EXCEPTIONS.get(n) != v} == {}


def test_the_platform_wheel_exceptions_are_still_needed() -> None:
    """An exception that no longer differs from uv.lock is stale and must be removed."""
    locked = _locked()
    pins = _pins()
    stale = {n for n, (pin, lock) in PLATFORM_WHEEL_EXCEPTIONS.items() if pins.get(n) != pin or locked.get(n) != lock}
    assert stale == set()


def test_the_graph_route_dependencies_are_pinned() -> None:
    assert {"rdflib", "jsonschema", "pyparsing"} <= _pins().keys()


def test_the_evaluate_metrics_path_dependencies_are_pinned() -> None:
    # sqlalchemy[asyncio] needs greenlet, which the bundle would otherwise resolve to its newest release.
    assert {"regex", "cedarpy", "sqlalchemy", "greenlet"} - _pins().keys() == set()
