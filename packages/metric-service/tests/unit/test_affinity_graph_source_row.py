# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One committed script writes the sources-table row for the real Neptune graph.

The sources API registers no graph source (no RDF_SPARQL in SourceSubType), yet the graph route and the governed import
read the row by namespace and source id. The script writes exactly that one row, keyed as the API keys its rows, mapped
by source_from_record to SPARQL 1.1. It leaves out namespaceId, the partition key of every sources GSI, so the
namespace's source list (whose response schema has no RDF_SPARQL) never sees it.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from coa_common.governed_model.sources import source_from_record

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[4]
SCRIPT = REPO / "packages" / "metric-service" / "examples" / "affinity_graph" / "register_graph_source.py"
CATALOG = REPO / "packages" / "metric-graph" / "demo" / "affinity" / "demo_catalog.json"
NAMESPACE = "7c6f0e5a-0000-4000-8000-0000000000a7"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("register_graph_source", SCRIPT)
    assert spec is not None and spec.loader is not None, SCRIPT
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Table:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def put_item(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {}


def _row() -> tuple[dict[str, Any], _Table]:
    table = _Table()
    item = _module().register(table, NAMESPACE, CATALOG)
    return item, table


def test_it_writes_one_row_keyed_as_the_sources_api_keys_its_rows() -> None:
    item, table = _row()
    assert len(table.calls) == 1 and table.calls[0]["Item"] == item
    source = json.loads(CATALOG.read_text())["source"]
    assert (item["PK"], item["SK"], item["sourceId"]) == (
        f"NS#{NAMESPACE}",
        f"SRC#{source['sourceId']}",
        "affinity_graph",
    )
    assert table.calls[0]["ConditionExpression"] == "attribute_not_exists(PK)"


def test_the_row_maps_to_sparql_on_the_demo_graph() -> None:
    item, _ = _row()
    assert (source_from_record(item).language, source_from_record(item).dialect) == ("sparql", "1.1")
    assert item["graph"] == "https://example.test/affinity/graph"


def test_the_row_stays_out_of_every_namespace_index() -> None:
    item, _ = _row()
    assert {"namespaceId", "sourceTypeCreatedAt", "createdAt"} & set(item) == set()
    assert item["registeredBy"].endswith("examples/affinity_graph/register_graph_source.py")
