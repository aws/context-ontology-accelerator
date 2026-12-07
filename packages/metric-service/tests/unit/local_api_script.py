# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The dev-only local API, loaded from ``scripts/local_api.py``: a program, not part of the coa_metrics package."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "local_api.py"


def _load():
    loaded = sys.modules.get("metric_service_local_api")
    if loaded is not None:
        return loaded
    spec = importlib.util.spec_from_file_location("metric_service_local_api", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


local_api = _load()
