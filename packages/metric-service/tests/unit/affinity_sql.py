# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The affinity demo as SQL tables and a governed SQL catalog.

The rows come unchanged from the graph demo's synthetic ``data.json`` (40 households, illustrative names): one
``households`` table and one ``<kind>_scores`` table per score kind. The catalog is the graph demo's, re-declared
over those tables: the same entity, the same four segments with the same parameter names and target IRIs, strict
``>`` on ``minScore``. It is in the ``legacy.import_namespace`` form that the governed-model import route takes.

Run: ``python affinity_sql.py <data.json> <out dir> [--source-id ID]`` writes the CSV files and ``catalog.json``.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
from typing import Any

DATA_SHA256 = "974922828b578b23cb0a459550e084df6b980e9fa97bfaff5738f140cb979659"
ID = "https://example.test/affinity/id/"
KINDS = ("app", "brand", "genre", "network")
SEGMENT_SUFFIX = "Affinity"


def load_data(path: Path) -> dict[str, Any]:
    """The demo rows, refused unless they are the reviewed ``data.json`` byte for byte."""
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != DATA_SHA256:
        raise ValueError(f"{path} has sha256 {digest}, not the reviewed {DATA_SHA256}")
    data: dict[str, Any] = json.loads(raw)
    return data


def household_id(household: str) -> str:
    """The household's key: the IRI the graph demo gives it."""
    return f"{ID}hh/{household}"


def target_id(kind: str, target: str) -> str:
    """A score target's value: the IRI the graph demo gives it, so both demos take the same parameters."""
    return f"{ID}{kind}/{target}"


def tables(data: dict[str, Any]) -> dict[str, list[list[str]]]:
    """Each table's rows, header first; scores keep the data's exact decimal spelling."""
    out: dict[str, list[list[str]]] = {"households": [["household_id", "dma"]]}
    out |= {f"{kind}_scores": [["household_id", "target", "score"]] for kind in KINDS}
    for household, row in sorted(data.items()):
        out["households"].append([household_id(household), row["dma"]])
        for kind in KINDS:
            for target, score in sorted(row["scores"].get(kind, {}).items()):
                out[f"{kind}_scores"].append([household_id(household), target_id(kind, target), score])
    return out


def _targets(data: dict[str, Any], kind: str) -> list[str]:
    return sorted({target_id(kind, t) for row in data.values() for t in row["scores"].get(kind, {})})


def _dataset(name: str, source_id: str, key: list[str], fields: list[dict[str, Any]]) -> dict[str, Any]:
    document = {"name": name, "source": {"dataSourceId": source_id, "table": name}, "primaryKey": key, "fields": fields}
    return {"kind": "dataset", "key": name, "document": document}


def _score_documents(data: dict[str, Any], source_id: str, kind: str) -> list[dict[str, Any]]:
    table = f"{kind}_scores"
    fields = [
        {"name": "household_id", "datatype": "string"},
        {"name": "target", "datatype": "string"},
        {"name": "score", "datatype": "decimal"},
    ]
    relationship = {
        "name": f"{table}_to_households",
        "from": table,
        "to": "households",
        "cardinality": "MANY_TO_ONE",
        "fromColumns": ["household_id"],
        "toColumns": ["household_id"],
    }
    segment = {
        "name": f"{kind}{SEGMENT_SUFFIX}",
        "scope": {"dataset": table},
        "parameters": [
            {"name": kind, "type": "enum", "allowedValues": _targets(data, kind), "operator": "="},
            {"name": "minScore", "type": "number", "minimum": "0", "maximum": "1", "default": "0.5", "operator": ">"},
        ],
        "absence": "no_row_or_edge",
        "body": {"sqlText": f"target = :{kind} AND score > :minScore"},
    }
    return [
        _dataset(table, source_id, ["household_id", "target"], fields),
        {"kind": "relationship", "key": relationship["name"], "document": relationship},
        {"kind": "segment", "key": segment["name"], "document": segment},
    ]


def catalog(data: dict[str, Any], source_id: str) -> dict[str, Any]:
    """The governed documents over the registered SQL source ``source_id``."""
    households = _dataset(
        "households",
        source_id,
        ["household_id"],
        [{"name": "household_id", "datatype": "string"}, {"name": "dma", "datatype": "string", "dimension": True}],
    )
    entity = {
        "name": "household",
        "identity": {"kind": "SQL_KEY", "dataset": "households", "key": ["household_id"]},
        "dimensions": ["households.dma"],
    }
    documents = [households, {"kind": "entity", "key": "household", "document": entity}]
    for kind in KINDS:
        documents += _score_documents(data, source_id, kind)
    return {"documents": documents, "loss": []}


def write(data: dict[str, Any], out: Path, source_id: str) -> dict[str, int]:
    """Write one CSV per table under ``out/<table>/`` and ``out/catalog.json``; return each table's row count."""
    counts = {}
    for name, rows in tables(data).items():
        folder = out / name
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / f"{name}.csv").open("w", newline="") as handle:
            csv.writer(handle, lineterminator="\n").writerows(rows)
        counts[name] = len(rows) - 1
    (out / "catalog.json").write_text(json.dumps(catalog(data, source_id), indent=1) + "\n")
    return counts


def main() -> None:
    """Write the tables and the catalog."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--source-id", default="affinity_sql")
    args = parser.parse_args()
    print(json.dumps(write(load_data(args.data), args.out, args.source_id)))


if __name__ == "__main__":
    main()
