# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The previous release's readers (fixtures/previous_release/v0.3.6), loaded as private modules for the tests."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

V0_3_6 = Path(__file__).resolve().parent / "fixtures" / "previous_release" / "v0.3.6"


def load(name: str) -> ModuleType:
    """The v0.3.6 module ``name`` (a byte copy listed in PROVENANCE.md), run against this tree's imports."""
    path = V0_3_6 / f"{name}.py.txt"
    module_name = f"_previous_release_v0_3_6_{name}"
    loader = importlib.machinery.SourceFileLoader(module_name, str(path))
    spec = importlib.util.spec_from_loader(module_name, loader)
    assert spec is not None
    if module_name in sys.modules:
        return sys.modules[module_name]
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module  # dataclasses read their module's namespace while the module runs
    loader.exec_module(module)
    return module
