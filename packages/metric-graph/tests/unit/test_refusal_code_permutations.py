# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""On graph, a request that triggers two refusals gets the same single code in every member order.

The criterion's three pairs, sent through execute_measure in every order of the request's members, each give one
code: an unknown segment beside an undeclared filter is unknown_metric (references); a segment named as the metric
beside an unbound parameter is wrong_kind; an unbound parameter on an ungrouped SUM whose fact predicate has no
declared cardinality is unbound_parameter (binding comes before composition).

Two binding refusals in two segments do NOT yet give one code: the shared request validator (step 3) stops at
the first failing segment, so the segment order picks unbound_parameter or out_of_bounds. That case is a strict
xfail, reported to integration.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from measure_support import JAZZ, PLACED, POLICY, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

UNBOUND = {"segment": "interested_in", "params": {}}
OUT_OF_BOUNDS = {"segment": "interested_in", "params": {"topic": JAZZ, "threshold": 5}}
PAIRS = {
    "unknown-segment+undeclared-filter": (
        {"segments": [{"segment": "nosuch"}], "metrics": ["sum_amount"],
         "filters": [{"dimension": "nosuch", "operator": "equals", "values": ["x"]}]},
        None, ("references", "unknown_metric")),
    "wrong-kind+unbound-parameter": ({"segments": [UNBOUND], "metrics": ["buyers"]}, None,
                                     ("references", "wrong_kind")),
    "unbound-parameter+fan-out": ({"segments": [UNBOUND], "metrics": ["sum_amount"]}, {**POLICY, PLACED: {}},
                                  ("binding", "unbound_parameter")),
}  # fmt: skip


def code(tmp_path: Path, request: dict[str, object], policy: dict[str, object] | None) -> tuple[object, object]:
    result = execute_measure(*write_fixture(tmp_path, policy=policy), request)
    assert result["status"] == "refused", result
    return result.get("stage"), result.get("code")


@pytest.mark.parametrize("pair", sorted(PAIRS))
def test_every_member_order_gives_the_same_code(tmp_path: Path, pair: str) -> None:
    request, policy, expected = PAIRS[pair]
    for index, order in enumerate(itertools.permutations(request.items())):
        (tmp_path / str(index)).mkdir()
        assert code(tmp_path / str(index), dict(order), policy) == expected, order


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="the shared validate_request step 3 stops at the first failing segment",
)
def test_two_binding_refusals_give_one_code_in_either_segment_order(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = code(tmp_path / "a", {"segments": [UNBOUND, OUT_OF_BOUNDS], "metrics": ["sum_amount"]}, None)
    second = code(tmp_path / "b", {"segments": [OUT_OF_BOUNDS, UNBOUND], "metrics": ["sum_amount"]}, None)
    assert first == second
