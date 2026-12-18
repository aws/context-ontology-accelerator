# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The handler reads the public legacy ``op`` strictly, on both routes.

Through the handler, the legacy filter form takes exactly the Smithy ``EvaluateFilterOp`` values (``eq``..``lte``);
the seams' own ``EQ``..``LTE`` is ``not_in_enum`` with nothing run, on the SQL route and on the graph route. A handler
call site that passed ``legacy_ops="seam"`` would answer them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from .refusal_words import ANY_REASON
from .test_evaluate_metrics_filters import _graph_members_with_fields
from .test_evaluate_metrics_operators_and_numbers import _governed
from .test_evaluate_metrics_segment_logic import _graph, _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

SEAM_OPS = ["EQ", "NE", "GT", "GTE", "LT", "LTE"]
REFUSED = {"status": "refused", "code": "not_in_enum", "message": ANY_REASON, "answerExecutions": 0}


@pytest.mark.parametrize("op", SEAM_OPS)
def test_the_sql_route_refuses_a_seam_op(op: str) -> None:
    _governed()
    call = {"entity": "customer", "metrics": ["revenue"], "filters": [{"field": "orders.amount", "op": op, "value": 5}]}
    status, body, executor, seen = _sql(call)
    assert (status, body, executor.calls, seen) == (200, REFUSED, [], [])


@pytest.mark.parametrize("op", SEAM_OPS)
def test_the_graph_route_refuses_a_seam_op(tmp_path: Path, op: str) -> None:
    _graph_members_with_fields()
    call: dict[str, Any] = {
        "entity": "member",
        "segments": [{"segment": "soccer_demographic"}],
        "metrics": ["member_count"],
    }
    call["filters"] = [{"field": "members.age", "op": op, "value": 2}]
    body, runtime = _graph(tmp_path, call)
    assert (body, runtime.requests) == (REFUSED, [])


@pytest.mark.parametrize("op", ["eq", "gte"])
def test_the_smithy_op_is_answered_on_the_graph_route(tmp_path: Path, op: str) -> None:
    _graph_members_with_fields()
    call: dict[str, Any] = {
        "entity": "member",
        "segments": [{"segment": "soccer_demographic"}],
        "metrics": ["member_count"],
    }
    call["filters"] = [{"field": "members.age", "op": op, "value": 2}]
    body, runtime = _graph(tmp_path, call)
    assert body["status"] == "ok" and len(runtime.requests) == 1, body
