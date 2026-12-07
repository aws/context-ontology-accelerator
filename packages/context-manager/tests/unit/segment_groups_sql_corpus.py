# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The affinity demo's governed SQL catalog as tier1's compiler sees it, for the segmentGroups tests."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.sources import Source
from coa_serve.tier1.governed_catalog import measure_catalog
from coa_serve.tier1.metric_types import MeasureCatalog

_REPO = Path(__file__).resolve().parents[4]
_DATA = _REPO / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity" / "data.json"
if not _DATA.exists():
    pytest.skip(f"{_DATA} is not in the public mirror", allow_module_level=True)
_SPEC = importlib.util.spec_from_file_location(
    "affinity_sql", _REPO / "packages" / "metric-service" / "tests" / "unit" / "affinity_sql.py"
)
assert _SPEC is not None and _SPEC.loader is not None
affinity_sql = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(affinity_sql)
AFFINITY_DATA = affinity_sql.load_data(_DATA)


def affinity_catalog() -> MeasureCatalog:
    """The affinity demo's governed SQL catalog (affinity_sql.catalog) as tier1's compiler sees it."""
    governed = Catalog(require_segment_semantics=False)
    governed.register_source("affinity", Source(data_source_id="affinity_sql", language="sql", dialect="TRINO"))
    import_namespace(governed, "affinity", affinity_sql.catalog(AFFINITY_DATA, "affinity_sql"), "segment-groups-test")
    return measure_catalog(governed, "affinity")
