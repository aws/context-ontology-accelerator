# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""M-1 (probes S15/S16): segment content is compared per EXISTS body, not flattened.

Moving the interest segment's topic triple into the buyers EXISTS keeps the flattened atom multiset but lets the
interest segment match any topic (opera: null becomes 180.00); it must refuse. Reordering whole bodies is equivalent."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from measure_support import OPERA, request, write_fixture

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_models import MeasureCompiled
from coa_metric_graph.measure_runtime import compile_measure
from coa_metric_graph.models import AdmissionError

SEGMENTS = ({"segment": "interest", "params": {"topic": OPERA}}, {"segment": "buyers"})
BODIES = re.compile(
    r"FILTER EXISTS \{ (\?member <https://example.test/fm/schema/affinity> \?\w*c0_v0 \.) "
    r"(\?\w*c0_v0 <https://example.test/fm/schema/target> <[^>]*opera> \.) \}(\s*)"
    r"FILTER EXISTS \{ (\?member <https://example.test/fm/schema/placed> \?\w*c1_v1 \.) \}"
)


def compiled(tmp_path: Path, group_by: str | None) -> MeasureCompiled:
    metrics, sources, catalog = write_fixture(tmp_path)
    item = compile_measure(metrics, sources, catalog, request("sum_amount", *SEGMENTS, group_by=group_by))
    assert isinstance(item, MeasureCompiled)
    return item


def rewritten(query: str, replacement: str) -> str:
    result, count = BODIES.subn(replacement, query)
    assert count >= 1 and result != query
    return result


@pytest.mark.parametrize("group_by", [None, "region"])
def test_a_topic_triple_moved_into_another_segment_refuses(tmp_path: Path, group_by: str | None) -> None:
    item = compiled(tmp_path, group_by)
    moved = rewritten(item.query, r"FILTER EXISTS { \1 }\3FILTER EXISTS { \2 \4 }")
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(moved, item.spec, item.source)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "final_query_shape")


@pytest.mark.parametrize("group_by", [None, "region"])
def test_reordered_segment_bodies_are_admitted(tmp_path: Path, group_by: str | None) -> None:
    item = compiled(tmp_path, group_by)
    guard_measure_query(rewritten(item.query, r"FILTER EXISTS { \4 }\3FILTER EXISTS { \1 \2 }"), item.spec, item.source)
