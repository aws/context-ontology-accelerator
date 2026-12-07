# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""In the published Smithy model, its docs and its examples, a member predicate is named for a segment.

The member that references one is ``segments[].segment``; ``metric`` names only aggregations. Read from the Smithy
source under ``models/``, which is canonical.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SMITHY_DIR = Path(__file__).resolve().parents[4] / "models/src/main/smithy"
MODEL = (SMITHY_DIR / "metric-service.smithy").read_text()
EXAMPLES = (SMITHY_DIR / "metric-service-examples.smithy").read_text()
SHAPE = re.compile(r"^(?:structure|list|map|union|enum|string|operation) (\w+)", re.M)


def _body(text: str, start: str) -> str:
    match = re.search(rf"^{re.escape(start)} \{{\n(.*?)\n\}}", text, re.S | re.M)
    assert match is not None, start
    return match.group(1)


def _members(body: str) -> dict[str, str]:
    return dict(re.findall(r"^\s+(\w+): (\w+)\s*$", body, re.M))


def _shape_blocks(text: str) -> dict[str, str]:
    """Each shape's text, with the doc comments that precede it."""
    starts = [m.start() for m in SHAPE.finditer(text)]
    blocks: dict[str, str] = {}
    for start in starts:
        doc_start = text.rfind("\n\n", 0, start) + 1
        match = SHAPE.match(text, start)
        assert match is not None
        line_end = text.find("\n", start)
        if line_end < 0:
            line_end = len(text)
        end = text.find("\n}", start) + 2 if "{" in text[start:line_end] else line_end
        assert end > start
        blocks[match.group(1)] = text[doc_start:end]
    return blocks


def test_shape_comments_belong_to_their_own_shape() -> None:
    text = "/// A segment.\nstructure Segment {\n    value: String\n}\n\n/// A metric.\nstring MetricName\n"
    assert "metric" not in _shape_blocks(text)["Segment"]
    assert "metric" in _shape_blocks(text)["MetricName"]
    assert "metric" in _shape_blocks(text.replace("A segment.", "A metric."))["Segment"]


def _call_members() -> dict[str, str]:
    """The members of the call: the EvaluateCall mixin that EvaluateMetrics and CompileMetrics both take."""
    for operation in ("EvaluateMetrics", "CompileMetrics"):
        assert "input := with [EvaluateCall] {" in _body(MODEL, f"operation {operation}"), operation
    return _members(_body(MODEL, "structure EvaluateCall"))


def test_the_call_references_each_segment_by_a_segment_member() -> None:
    call = _call_members()
    assert call["segments"] == "EvaluateSegmentList"
    assert _members(_body(MODEL, "list EvaluateSegmentList")) == {"member": "EvaluateSegment"}
    segment = _body(MODEL, "structure EvaluateSegment")
    assert re.search(r"@required\n\s+segment: String", segment)
    assert not [name for name in _members(segment) if "metric" in name.lower()]


def test_metric_members_of_the_call_name_only_aggregations() -> None:
    call = _call_members()
    assert {name: target for name, target in call.items() if "metric" in name.lower()} == {
        "metrics": "MetricReferenceList",
        "expectedMetricRevisions": "EvaluateRevisionMap",
    }
    assert "Metric names" in _shape_blocks(MODEL)["MetricReferenceList"]


def test_segment_shape_docs_never_call_a_segment_a_metric() -> None:
    for name, block in _shape_blocks(MODEL).items():
        if "Segment" in name:
            assert not re.search(r"metric", block.replace("EvaluateMetrics", ""), re.I), name


def test_every_example_segment_entry_uses_the_segment_member() -> None:
    examples = EXAMPLES.split("apply EvaluateMetrics @examples([\n", 1)[1].split("\n])", 1)[0]
    entries = re.findall(r"segments: \[\s*\{\s*(\w+):", examples)
    assert entries and set(entries) == {"segment"}
    assert not re.search(r"segments: \[[^\]]*\bmetric\w*:", examples)
