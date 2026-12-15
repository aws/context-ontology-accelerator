# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Glue tables the loader declares read the demo CSV files as written."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.unit

FOLDER = Path(__file__).resolve().parents[2] / "examples" / "affinity_sql"


def _module(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, FOLDER / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_each_table_skips_the_header_and_types_the_score_exactly() -> None:
    table = _module("load_glue")._table_input("app_scores", ["housemate_id", "target", "score"], "s3://b/affinity/x/")
    assert table["Parameters"]["skip.header.line.count"] == "1"
    columns = {c["Name"]: c["Type"] for c in table["StorageDescriptor"]["Columns"]}
    assert columns == {"housemate_id": "string", "target": "string", "score": "decimal(3,2)"}
    assert table["StorageDescriptor"]["SerdeInfo"]["Parameters"]["field.delim"] == ","


def test_every_column_the_demo_writes_has_a_declared_type() -> None:
    sql = _module("affinity_sql")
    data = sql.load_data(FOLDER.parents[3] / "packages" / "metric-graph" / "demo" / "affinity" / "data.json")
    loader = _module("load_glue")
    for name, rows in sql.tables(data).items():
        assert [c["Name"] for c in loader._columns(rows[0])] == rows[0], name


def test_no_score_needs_more_than_two_decimal_places() -> None:
    sql = _module("affinity_sql")
    data = sql.load_data(FOLDER.parents[3] / "packages" / "metric-graph" / "demo" / "affinity" / "data.json")
    scores = [row[2] for name, rows in sql.tables(data).items() if name.endswith("_scores") for row in rows[1:]]
    assert scores and all(len(s.split(".")[1]) <= 2 and float(s) <= 9.99 for s in scores)
