# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every name evaluate_metrics reads off one of its adapter modules exists on that module.

An adapter that loses or renames a function leaves its caller raising ``AttributeError`` only on the route that
calls it (a graph call, a compile), where a happy-path test of another route would not see it. This reads the
caller's source, so no route has to run.
"""

from __future__ import annotations

import ast
import importlib
import inspect

import pytest
from coa_metrics.api import evaluate_metrics

pytestmark = pytest.mark.unit


def _adapter_names() -> list[tuple[str, str]]:
    """(module, attribute) for each ``module.attribute`` the source reads, where ``module`` is an imported module."""
    tree = ast.parse(inspect.getsource(evaluate_metrics))
    imported = {
        name: getattr(evaluate_metrics, name)
        for name in dir(evaluate_metrics)
        if inspect.ismodule(getattr(evaluate_metrics, name))
    }
    found = {
        (node.value.id, node.attr)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in imported
    }
    return sorted(found)


def test_the_source_reads_names_off_the_adapter_modules() -> None:
    modules = {module for module, _ in _adapter_names()}
    assert {"graph_source", "graph_timing", "metric_grant", "readable_catalog"} <= modules


@pytest.mark.parametrize(("module", "attribute"), _adapter_names())
def test_the_name_exists_on_its_module(module: str, attribute: str) -> None:
    target = getattr(evaluate_metrics, module)
    assert hasattr(importlib.import_module(target.__name__), attribute), f"{target.__name__}.{attribute} is missing"
