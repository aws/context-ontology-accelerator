# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The console's SPARQL Aggregation builder writes segment bodies as stored trees, not text.

tests/unit/fixtures/sparql-builder-trees.json pairs each text with the tree the builder writes for it
(packages/web-app/src/pages/sparql-segment-builder.test.ts). Here the server's text parser gives that same tree, and a
segment with that tree as its body is admitted and stored unchanged, so a builder-made segment is the segment the same
text would make, and one the graph engine can load, so create and update admit it. The cases marked refusedAtSave
are typed-literal trees an earlier release stored: the parser still gives them and the store keeps them unchanged,
but create and update refuse them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from coa_common.governed_model.compilable import require_compilable
from coa_common.governed_model.refusals import UNSUPPORTED_SYNTAX, ModelError
from coa_common.governed_model.segments import decode_segment, encode_segment
from coa_common.governed_model.sparql_text import parse_sparql

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[4]
CASES: list[dict[str, Any]] = json.loads(
    (REPO / "tests" / "unit" / "fixtures" / "sparql-builder-trees.json").read_text(encoding="utf-8")
)["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_text_parses_to_the_builders_tree(case: dict[str, Any]) -> None:
    names = {p["name"] for p in case["parameters"]}
    assert {**parse_sparql(case["text"], "member", names), "languageVersion": "1.1"} == case["tree"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_a_segment_with_the_builders_tree_is_stored_unchanged(case: dict[str, Any]) -> None:
    doc = {
        "name": "built",
        "scope": {"entityId": "household"},
        "parameters": case["parameters"],
        "absence": "no_row_or_edge",
        "body": {"sparql": case["tree"]},
    }
    assert encode_segment(decode_segment(doc, "built"))["body"] == {"sparql": case["tree"]}


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_write_time_check_admits_every_tree_but_the_stored_typed_literal_ones(case: dict[str, Any]) -> None:
    """A case marked refusedAtSave is a typed-literal tree an earlier release stored: still read, refused at save."""
    doc = {
        "name": "built",
        "scope": {"entityId": "household"},
        "parameters": case["parameters"],
        "absence": "no_row_or_edge",
        "body": {"sparql": case["tree"]},
    }
    segment = decode_segment(doc, "built")
    if case.get("refusedAtSave"):
        with pytest.raises(ModelError) as refused:
            require_compilable(segment)
        assert refused.value.code == UNSUPPORTED_SYNTAX
    else:
        require_compilable(segment)
