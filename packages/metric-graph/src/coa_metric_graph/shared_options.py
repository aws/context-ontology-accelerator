# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The one shared reading of segment options and filters (coa_common.segment_options, filter_options), never a copy.

Where coa_common is installed (the integration environment) it is imported. The standalone prototype venv cannot run
coa_common's package __init__ (it needs boto3), so there coa_common is registered as a bare package over this
checkout's libs/common/src/coa_common, and only the modules these readings need are loaded from that source; they and
their coa_common dependencies import only the standard library. Only coa_common itself being absent selects the
checkout; any other import failure, or a checkout without the source, is raised. The checkout
is found only then, so an installed bundle (Lambda /var/task, four parents deep) never looks for one.
"""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from typing import TYPE_CHECKING


def checkout() -> Path:
    """This checkout's root, four levels above this file."""
    parents = Path(__file__).resolve().parents
    if len(parents) < 5:
        raise ImportError(f"coa_common is not installed and {__file__} is not inside a checkout")
    return parents[4]


def __getattr__(name: str) -> Path:
    """CHECKOUT, resolved when it is read (tests read it; the deployed modules never do)."""
    if name == "CHECKOUT":
        return checkout()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def load(root: Path | None = None, module: str = "segment_options") -> types.ModuleType:
    """coa_common.<module> (segment_options, filter_options, ...): installed, else from the checkout's libs/common."""
    try:
        return importlib.import_module(f"coa_common.{module}")
    except ModuleNotFoundError as error:
        if error.name != "coa_common":
            raise
    source = (root or checkout()) / "libs" / "common" / "src" / "coa_common"
    if not (source / f"{module}.py").is_file() or not (source / "flags.py").is_file():
        raise ImportError(f"coa_common is not installed and {source} has no {module}.py and flags.py")
    package = sys.modules.get("coa_common")
    if package is None or list(getattr(package, "__path__", [])) != [str(source)]:
        for name in [name for name in sys.modules if name == "coa_common" or name.startswith("coa_common.")]:
            del sys.modules[name]
        package = types.ModuleType("coa_common", "The checkout's coa_common source, without its package __init__")
        package.__path__ = [str(source)]
        sys.modules["coa_common"] = package
    return importlib.import_module(f"coa_common.{module}")


if TYPE_CHECKING:  # the calls are checked against coa_common's own modules
    from coa_common import filter_options as filter_options
    from coa_common import request_validation as request_validation
    from coa_common import segment_options as segment_options
    from coa_common import sparql_parse_lock as sparql_parse_lock
else:
    segment_options = load()
    filter_options = load(module="filter_options")  # one reading of a filter on every layer
    request_validation = load(module="request_validation")  # one request validator on every layer
    sparql_parse_lock = load(module="sparql_parse_lock")  # one SPARQL parse lock for the whole process
