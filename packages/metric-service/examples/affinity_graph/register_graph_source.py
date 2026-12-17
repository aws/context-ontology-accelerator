# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Register the Neptune affinity graph as a source of one namespace, by script.

The sources API registers database and document sources only; it has no graph (RDF_SPARQL) source type. This writes
the one sources-table row the graph route and the governed-model import read: keyed as the API keys its rows, from the
demo catalog's source (id ``affinity_graph``, graph ``https://example.test/affinity/graph``). It leaves out
``namespaceId``, the partition key of every sources-table index, so the namespace's source list, whose response schema
has no RDF_SPARQL, never reads it. The row is written once (conditional on absence).

Run: ``python register_graph_source.py --profile P --region R --table <sources table> --namespace-id N``.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3

CATALOG = Path(__file__).resolve().parents[4] / "packages/metric-graph/demo/affinity/demo_catalog.json"
REGISTERED_BY = "script:packages/metric-service/examples/affinity_graph/register_graph_source.py"


def graph_row(namespace: str, catalog: Path) -> dict[str, Any]:
    """The sources-table item for the demo catalog's graph source in ``namespace``."""
    source = json.loads(catalog.read_text())["source"]
    return {
        "PK": f"NS#{namespace}",
        "SK": f"SRC#{source['sourceId']}",
        "sourceId": source["sourceId"],
        "name": "affinity-demo-graph",
        "sourceType": "GRAPH",
        "sourceSubType": source["sourceSubType"],
        "graph": source["graph"],
        "status": "REGISTERED",
        "registeredBy": REGISTERED_BY,
        "registeredAt": datetime.now(UTC).isoformat(),
    }


def register(table: Any, namespace: str, catalog: Path = CATALOG) -> dict[str, Any]:
    """Write the row once; a second run raises the table's ConditionalCheckFailedException."""
    item = graph_row(namespace, catalog)
    table.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
    return item


def main() -> None:
    """Write the row and print it."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--table", required=True)
    parser.add_argument("--namespace-id", required=True)
    args = parser.parse_args()
    table = boto3.Session(profile_name=args.profile, region_name=args.region).resource("dynamodb").Table(args.table)
    print(json.dumps(register(table, args.namespace_id), indent=1))


if __name__ == "__main__":
    main()
