# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The governed-model import body of the affinity demo catalog for one registered graph source.

The demo catalog names the script-registered source ``affinity_graph``. A source registered through Connect Source has a
generated id, so this re-targets every ``dataSourceId`` of the catalog to that id and prints the body that
``POST /namespaces/{namespaceId}/import-metrics`` takes.

Run: ``python import_body.py <source id> [demo_catalog.json] > body.json``.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

CATALOG = Path(__file__).resolve().parents[4] / "packages/metric-graph/demo/affinity/demo_catalog.json"


def _retarget(value: Any, old: str, new: str) -> Any:
    if isinstance(value, dict):
        return {k: new if k == "dataSourceId" and v == old else _retarget(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [_retarget(v, old, new) for v in value]
    return value


def import_body(catalog: dict[str, Any], source_id: str) -> dict[str, Any]:
    """The import body: the catalog's documents with every ``dataSourceId`` of its source set to ``source_id``."""
    old = catalog["source"]["sourceId"]
    documents = _retarget(copy.deepcopy(catalog["documents"]), old, source_id)
    return {"dataSourceId": source_id, "documents": documents, "loss": list(catalog.get("loss", []))}


def main() -> None:
    """Print the import body for the source id given."""
    catalog = Path(sys.argv[2]) if len(sys.argv) > 2 else CATALOG
    print(json.dumps(import_body(json.loads(catalog.read_text()), sys.argv[1]), indent=1))


if __name__ == "__main__":
    main()
