# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A ``maxMembers`` that is not an integer is the typed members refusal.

``true``, ``false``, ``"10"``, ``10.0`` and ``null`` are ``invalid_type``, never the schema's untyped 400, and an
integer outside the bound, a bound above the route's own ceiling included, is
``out_of_bounds``; always 0 answer executions, alike on the SQL and the SPARQL twin.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from .refusal_words import ANY_REASON
from .test_evaluate_metrics_language_neutral import BODIES, _graph, _sql

pytestmark = pytest.mark.unit

CASES: list[tuple[Any, str]] = [
    (True, "invalid_type"),
    (False, "invalid_type"),
    ("10", "invalid_type"),
    (10.0, "invalid_type"),
    (None, "invalid_type"),
    (0, "out_of_bounds"),
    (100_001, "out_of_bounds"),  # above every route's ceiling; a route's own, lower ceiling refuses below
]
REFUSED = {"status": "refused", "answerExecutions": 0, "message": ANY_REASON}


@pytest.mark.parametrize(("bound", "code"), CASES)
def test_the_sql_route_refuses_a_bad_bound_typed(bound: Any, code: str) -> None:
    assert _sql(json.dumps({**BODIES["members"], "maxMembers": bound})) == (200, {**REFUSED, "code": code})


@pytest.mark.parametrize(("bound", "code"), CASES)
def test_the_graph_route_refuses_a_bad_bound_typed(tmp_path: Path, bound: Any, code: str) -> None:
    text = json.dumps({**BODIES["members"], "maxMembers": bound})
    assert _graph(tmp_path, text) == (200, {**REFUSED, "code": code})


@pytest.mark.parametrize("bound", [1001, 10_000])
def test_a_bound_above_the_route_ceiling_is_refused_on_both_routes(tmp_path: Path, bound: int) -> None:
    sql = _sql(json.dumps({**BODIES["members"], "maxMembers": bound}))
    graph = _graph(tmp_path, json.dumps({**BODIES["members"], "maxMembers": bound}))
    assert sql == (200, {**REFUSED, "code": "out_of_bounds"}), sql
    assert graph == (200, {**REFUSED, "code": "out_of_bounds"}), graph
