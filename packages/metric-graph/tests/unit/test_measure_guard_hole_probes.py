# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The seven guard holes the graph guard probes found.

An allowlisted operator wrapping a pinned aggregate (U16, U17, U18, G04, G05, M03) or a segment helper that is the
group variable in a member count (M02, precondition 1) must refuse at the guard with the profile code
(final_query_shape).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from measure_support import request, write_fixture

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure
from coa_metric_graph.models import AdmissionError


def wrap(cell: str, then: str, otherwise: str):
    """Wrap the aggregate bound to ?cell in IF(aggregate >= 0, then, otherwise)."""

    def mutate(query: str) -> str:
        pattern = re.compile(
            r"\((?P<agg>(?:SUM|COUNT)\((?:[^()]|\([^()]*(?:\([^()]*\))*[^()]*\))*\)) AS \?" + cell + r"\)"
        )
        found = pattern.search(query)
        assert found is not None, cell
        return query.replace(found.group(0), f"(IF({found.group('agg')} >= 0, {then}, {otherwise}) AS ?{cell})", 1)

    return mutate


def wrap_validity(query: str) -> str:
    """Wrap the v5 validity aggregate, whose nesting is too deep for the regular expression above."""
    end = query.index(" AS ?nonNumeric)")
    start = query.rindex("(SUM(IF(DATATYPE", 0, end)
    aggregate = query[start + 1 : end]
    return query[:start] + f"(IF({aggregate} >= 0, 0, 1)" + query[end:]


def segment_helper_is_group_variable(query: str) -> str:
    return re.sub(r"\?c0_v0\b", "?d", re.sub(r"\?t_c0_v0\b", "?t_d", query))


PROBES = {
    "U16 identity cell wrapped": (("sum_amount", None), wrap("invalid", "0", "1")),
    "U17 validity cell wrapped": (("sum_amount", None), wrap_validity),
    "U18 rows cell wrapped": (("sum_amount", None), wrap("rows", "3", "0")),
    "G04 allFacts forced": (("sum_amount", "region"), wrap("allFacts", "1000000", "0")),
    "G05 anyFacts forced": (("sum_amount", "region"), wrap("anyFacts", "0", "0")),
    "M03 allMembers forced": (("member_count", "region"), wrap("allMembers", "2", "0")),
    "M02 segment helper is the group variable": (("member_count", "region"), segment_helper_is_group_variable),
}


@pytest.mark.parametrize("name", sorted(PROBES))
def test_review_probe_refuses_at_the_guard(tmp_path: Path, name: str) -> None:
    (metric, group_by), mutate = PROBES[name]
    metrics, sources, catalog = write_fixture(tmp_path, "MISSING_REGION")
    item = compile_measure(metrics, sources, catalog, request(metric, group_by=group_by))
    query = mutate(item.query)
    assert query != item.query
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    payload = caught.value.payload
    assert (payload.stage, payload.code) == ("guard", "final_query_shape")
