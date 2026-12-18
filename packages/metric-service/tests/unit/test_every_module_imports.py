# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every ``coa_metrics`` module imports.

The metric API Lambda imports its handlers at cold start, so one module that names something another no longer defines
takes every route down. This collects what each import raises, so the failing module and name are in the message.
"""

from __future__ import annotations

import importlib
import pkgutil

import coa_metrics
import pytest

pytestmark = pytest.mark.unit


def test_every_coa_metrics_module_imports() -> None:
    failures = []
    for module in pkgutil.walk_packages(coa_metrics.__path__, f"{coa_metrics.__name__}."):
        try:
            importlib.import_module(module.name)
        except Exception as exc:  # any failure to import is the finding
            failures.append(f"{module.name}: {type(exc).__name__}: {exc}")
    assert failures == []
