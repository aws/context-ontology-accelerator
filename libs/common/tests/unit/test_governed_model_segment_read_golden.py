# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every committed segment document reads as at
22cbc937.

The documents are each segment import document in the committed fixtures (many with an authored SPARQL text body)
and each stored segment tree of a served catalog. For each, ``encode_segment(decode_segment(doc))`` and
``render_sparql`` of its body, or its refusal, equal the golden that ``read_back`` wrote from a git-archive export of
22cbc937 (tests/unit/fixtures/segment-read-golden.json).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from coa_common.governed_model.bodies import SparqlBody
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.segments import decode_segment, encode_segment
from coa_common.governed_model.sparql_text import render_sparql

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[4]
GOLDEN = REPO / "tests" / "unit" / "fixtures" / "segment-read-golden.json"
SOURCES = (
    "packages/metric-graph/demo/affinity/demo_catalog.json",
    "packages/metric-service/tests/unit/fixtures/affinity_demo/demo_catalog.json",
    "packages/metric-service/tests/unit/fixtures/tv_demo/demo_catalog.json",
    "tests/unit/fixtures/graph-segment-create-body.json",
    "packages/context-manager/tests/fixtures/graph_tier1/affinity_catalog.json",
    "packages/metric-service/tests/unit/fixtures/client_contract/panel_catalog.json",
    "tests/unit/fixtures/evaluate-graph-metric-call.json",
)


def _segment_documents(value: Any, found: list[tuple[str, dict[str, Any]]]) -> None:
    """Import documents ({kind: segment, key, document}) and stored trees (catalog segments with a segmentId)."""
    if isinstance(value, dict):
        if value.get("kind") == "segment" and isinstance(value.get("document"), dict):
            found.append((str(value.get("key", "")), value["document"]))
        for key, child in value.items():
            if key == "segments" and isinstance(child, list):
                for doc in child:
                    if isinstance(doc, dict) and isinstance(doc.get("segmentId"), str):
                        found.append((doc["segmentId"], {k: v for k, v in doc.items() if k != "segmentId"}))
            else:
                _segment_documents(child, found)
    elif isinstance(value, list):
        for child in value:
            _segment_documents(child, found)


def _read(segment_id: str, doc: dict[str, Any]) -> dict[str, Any]:
    try:
        segment = decode_segment(doc, segment_id or "golden")
    except ModelError as error:
        return {"refused": error.code, "message": str(error)}
    rendered = render_sparql(segment.body) if isinstance(segment.body, SparqlBody) else None
    return {"encoded": encode_segment(segment), "rendered": rendered}


def read_back() -> dict[str, Any]:
    """Each committed segment document as this code reads it, keyed by file and position."""
    out: dict[str, Any] = {}
    for source in SOURCES:
        found: list[tuple[str, dict[str, Any]]] = []
        _segment_documents(json.loads((REPO / source).read_text()), found)
        for i, (segment_id, doc) in enumerate(found):
            out[f"{source}#{i}:{segment_id}"] = _read(segment_id, doc)
    return out


def test_every_committed_segment_document_reads_as_at_22cbc937() -> None:
    golden = json.loads(GOLDEN.read_text())
    assert len(golden["segments"]) == 21  # 20 with a SPARQL body; one served segment, a governed metric's, has no body
    assert read_back() == golden["segments"]
