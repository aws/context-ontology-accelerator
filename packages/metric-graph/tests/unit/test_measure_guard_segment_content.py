# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""m-3: the guard binds segment content, not only the segment count.

A VALUES term swapped consistently on every side (jazz -> blues, probe B01), a parameter value re-typed (a typed
decimal threshold as a plain string or as a double), or an extra filter on ?member inside a segment, applied on one
side or on every side, must refuse at the guard."""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import BLUES, ID, JAZZ, request, write_fixture

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure
from coa_metric_graph.models import AdmissionError

INTERESTED = {"segment": "interested_in", "params": {"topic": JAZZ}}
MUTATIONS = {
    "VALUES term swapped on every side": lambda q: q.replace(f"<{JAZZ}>", f"<{BLUES}>"),
    "typed threshold as a plain string": lambda q: q.replace(
        '"0.5"^^<http://www.w3.org/2001/XMLSchema#decimal>', '"0.5"'
    ),
    "extra member filter in a segment": lambda q: q.replace(
        "FILTER EXISTS { ", f"FILTER EXISTS {{ FILTER (?member != <{ID}C1>) ", 1
    ),
    "threshold re-typed as double on every side": lambda q: q.replace(
        '"0.5"^^<http://www.w3.org/2001/XMLSchema#decimal>', '"0.5"^^<http://www.w3.org/2001/XMLSchema#double>'
    ),
    "extra member filter on every side": lambda q: q.replace(
        "FILTER EXISTS { ", f"FILTER EXISTS {{ FILTER (?member != <{ID}C1>) "
    ),
}
SHAPES = [("sum_amount", None), ("sum_amount", "region"), ("member_count", "region")]


@pytest.mark.parametrize("name", sorted(MUTATIONS))
@pytest.mark.parametrize(("metric", "group_by"), SHAPES)
def test_segment_content_is_bound_to_the_request(tmp_path: Path, name: str, metric: str, group_by: str | None) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    item = compile_measure(metrics, sources, catalog, request(metric, INTERESTED, group_by=group_by))
    query = MUTATIONS[name](item.query)
    if query == item.query:
        pytest.skip("mutation does not apply to this shape (no EXISTS in a member count)")
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "final_query_shape")
