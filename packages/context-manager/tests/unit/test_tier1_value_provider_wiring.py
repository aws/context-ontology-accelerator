# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve always gives Tier 1's fragment path its value index: no switch leaves ``value_provider`` None.

A None provider makes the orchestrator skip the fragment path, so a wiring that drops it would silently stop answering
fragment metrics.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from unittest.mock import MagicMock

import pytest
from coa_serve import main
from coa_serve.tier1.value_index import SqlValueIndex

pytestmark = pytest.mark.unit


def test_the_orchestrator_is_given_the_value_index_built_on_the_firewall_and_executor() -> None:
    tree = ast.parse(textwrap.dedent(inspect.getsource(main._ensure_initialized)))
    (orchestrator,) = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Orchestrator"
    ]
    (provider,) = [kw.value for kw in orchestrator.keywords if kw.arg == "value_provider"]
    assert isinstance(provider, ast.Call) and getattr(provider.func, "id", None) == "_build_value_index"
    assert [getattr(arg, "id", None) for arg in provider.args] == ["firewall", "query_executor"]


def test_the_value_index_is_built_without_any_switch() -> None:
    assert isinstance(main._build_value_index(MagicMock(), MagicMock()), SqlValueIndex)
