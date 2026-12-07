# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The affinity fixture catalog imports under the library default.

A default ``Catalog()`` requires each compared parameter's operator and each segment's absence semantics.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

DEMO = Path(__file__).resolve().parents[4] / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity"
if not DEMO.exists():
    pytest.skip(f"{DEMO} is not in the public mirror", allow_module_level=True)


def test_the_graph_source_catalog_imports_under_the_default_catalog() -> None:
    docs = json.loads((DEMO / "demo_catalog.json").read_text())["documents"]
    catalog = Catalog()
    catalog.register_source("DEMO", Source("affinity_graph", "sparql", "1.1"))
    report = import_namespace(catalog, "DEMO", {"documents": docs, "loss": []}, principal="demo")
    assert report["imported"] == len(docs)
    declared = {
        s.name: (s.absence, [p.operator for p in s.parameters if p.name == "minScore"])
        for s in catalog.segments("DEMO")
    }
    expected = {name: ("no_row_or_edge", [">=" if name == "appAffinityAtLeast" else ">"]) for name in declared}
    assert declared == expected and len(declared) == 5
