# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A count helper's variable is its own: renamed onto a SELECT alias of the query (?sum, ?rows, ?n), it is refused.

The helper is joined on ?member only; its count variable must not also name a cell or a side's projected value,
whether the helper counts a threshold or stands for a grouped segment as a member set.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from local_graph_fix import local_graph_fix  # noqa: F401 - the fixture
from test_measure_count_threshold import READS, paths
from test_measure_member_sets import GROUPED

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure
from coa_metric_graph.models import AdmissionError

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("local_graph_fix")]

HELPER = re.compile(r"AS (\?\w*c\d+_n)\)")
ALIAS = re.compile(r"AS (\?\w+)\)")
CASES = {
    **{f"count-{name}": read for name, read in READS.items()},
    **{
        f"member-set-{name}-{metric}": {**request, "metrics": [metric], "groupBy": [{"field": "region"}]}
        for name, (request, _) in GROUPED.items()
        for metric in ("member_count", "sum_amount")
    },
}


def renamings(query: str) -> list[tuple[str, str]]:
    helpers = set(HELPER.findall(query))
    aliases = set(ALIAS.findall(query)) - helpers
    return [(helper, alias) for helper in sorted(helpers) for alias in sorted(aliases)]


@pytest.mark.parametrize("anchor", [False, True])
@pytest.mark.parametrize("name", sorted(CASES))
def test_the_guard_refuses_a_helper_named_as_an_outer_alias(tmp_path: Path, name: str, anchor: bool) -> None:
    item = compile_measure(*paths(tmp_path), CASES[name], anchor=anchor)
    guard_measure_query(item.query, item.spec, item.source)
    pairs = renamings(item.query)
    if not pairs:
        assert not (anchor and name.startswith("member-set-")), item.query  # member sets always render helpers
        pytest.skip("this shape renders no count helper")
    accepted = []
    for helper, alias in pairs:
        try:
            guard_measure_query(re.sub(re.escape(helper) + r"\b", alias, item.query), item.spec, item.source)
        except AdmissionError as caught:
            assert caught.payload.stage == "guard", caught.payload
        else:
            accepted.append((helper, alias))
    assert not accepted, accepted


@pytest.mark.parametrize("read", ["grouped-sum", "grouped-members"])
def test_a_helper_outside_the_profile_is_refused_with_its_own_reason(tmp_path: Path, read: str) -> None:
    item = compile_measure(*paths(tmp_path), READS[read])
    distinct = item.query.replace("OPTIONAL { SELECT ?member", "OPTIONAL { SELECT DISTINCT ?member", 1)
    assert distinct != item.query, item.query
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(distinct, item.spec, item.source)
    assert caught.value.payload.message == "Operation Distinct is outside the measure profile", caught.value.payload
