# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A structured call names declared objects and typed values only, on both backends.

A body, SQL or SPARQL text, an endpoint, a graph IRI, a predicate, or a table or column name, anywhere in the call
(top level, a segment, a filter, a groupBy entry), is refused ``undeclared_field`` before anything runs: the SQL
route's executor and tier1 seam see no call, and the graph route's runtime gets no request.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from .test_evaluate_metrics_graph import SOCCER_MOMS_INTO_JAZZ, declare_member
from .test_evaluate_metrics_operators_and_numbers import _governed
from .test_evaluate_metrics_segment_logic import _graph, _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

FORBIDDEN = {
    "body": {"sql": {"predicate": "1 = 1"}},
    "sql": "SELECT 1",
    "sparql": "SELECT * WHERE { ?s ?p ?o }",
    "endpoint": "https://neptune.example.test:8182/sparql",
    "graph": "https://example.test/graph",
    "graphIri": "https://example.test/graph",
    "predicate": "https://example.test/schema/secret",
    "table": "orders",
    "column": "amount",
}
PLACES = ("call", "segment", "filter", "groupBy")
SQL_CALL = {
    "entity": "customer",
    "segments": [{"segment": "credit_at_least", "params": {"floor": 5}}],
    "metrics": ["revenue"],
}


def _carrying(call: dict[str, Any], place: str, member: str, filter_on: str) -> dict[str, Any]:
    value = FORBIDDEN[member]
    if place == "call":
        return {**call, member: value}
    if place == "segment":
        first, *rest = call["segments"]
        return {**call, "segments": [{**first, member: value}, *rest]}
    if place == "filter":
        return {**call, "filters": [{"dimension": filter_on, "operator": "equals", "values": [1], member: value}]}
    return {**call, "groupBy": [{"field": filter_on, member: value}]}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("member", list(FORBIDDEN))
def test_evaluate_refuses_query_text_and_scope_fields_on_sql(member: str, place: str) -> None:
    _governed()
    status, body, executor, seen = _sql(_carrying(SQL_CALL, place, member, "orders.amount"))
    assert (status, body["status"], body.get("code"), body["answerExecutions"]) == (
        200,
        "refused",
        "undeclared_field",
        0,
    )
    assert executor.calls == [] and seen == []


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("member", list(FORBIDDEN))
def test_evaluate_refuses_query_text_and_scope_fields_on_graph(member: str, place: str, tmp_path: Path) -> None:
    declare_member()
    body, runtime = _graph(tmp_path, _carrying(SOCCER_MOMS_INTO_JAZZ, place, member, "members.age"))
    assert (body["status"], body.get("code"), body["answerExecutions"]) == ("refused", "undeclared_field", 0), body
    assert runtime.requests == []
