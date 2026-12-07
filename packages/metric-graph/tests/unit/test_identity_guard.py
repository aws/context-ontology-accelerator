# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

import pytest

from coa_metric_graph.compiler import COUNT_PROJECTION, IDENTITY_PROJECTION, MEMBER_ORDER, compile_request
from coa_metric_graph.guard import guard_query
from coa_metric_graph.models import AdmissionError

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
METRICS = EXAMPLES / "metrics.yaml"
SOURCES = EXAMPLES / "source-policy.json"
COUNT = {"conditions": [{"metric": "interest", "preset": "jazz_direct"}], "read": "count"}
MEMBERS = {**COUNT, "read": "members"}
SWAPPED = "(SUM(IF(isIRI(?member), 0, 1)) AS ?count) (COUNT(DISTINCT ?member) AS ?invalid)"
IN_BODY = ("  }\n}", "    FILTER (isIRI(?member))\n  }\n}")
TAMPERED_COUNT = {
    "identity_projection_dropped": [(f" {IDENTITY_PROJECTION}", "")],
    "other_variable_tested": [("isIRI(?member)", "isIRI(?c0_v1)")],
    "bound_instead_of_is_iri": [("isIRI(?member), 0, 1", "BOUND(?member), 0, 1")],
    "branches_never_count": [("0, 1))", "0, 0))")],
    "distinct_sum": [("SUM(IF", "SUM(DISTINCT IF")],
    "aliases_swapped": [(f"{COUNT_PROJECTION} {IDENTITY_PROJECTION}", SWAPPED)],
    "constant_invalid_with_having": [
        (IDENTITY_PROJECTION, "(0 AS ?invalid)"),
        ("\nLIMIT 1", "\nHAVING (SUM(IF(isIRI(?member), 0, 1)) >= 0)\nLIMIT 1"),
    ],
    "grouped_by_member": [("\nLIMIT 1", "\nGROUP BY ?member\nLIMIT 1")],
    "ordered_count": [("\nLIMIT 1", "\nORDER BY ?count\nLIMIT 1")],
    "member_ordered_count": [("\nLIMIT 1", f"\n{MEMBER_ORDER}\nLIMIT 1")],
    "is_iri_in_body": [IN_BODY],
}
TAMPERED_MEMBERS = {
    "iri_first_order": [("ASC(isIRI(?member))", "DESC(isIRI(?member))")],
    "member_only_order": [(MEMBER_ORDER, "ORDER BY ?member")],
    "extra_order_key": [(MEMBER_ORDER, f"{MEMBER_ORDER} (EXISTS {{ GRAPH <urn:other> {{ ?member ?p ?o . }} }})")],
    "literal_first_key": [("ASC(isIRI(?member))", "ASC(isLiteral(?member))")],
    "descending_member_key": [(MEMBER_ORDER, "ORDER BY ASC(isIRI(?member)) DESC(?member)")],
    "grouped_having_identity": [
        ("\nORDER BY", "\nGROUP BY ?member HAVING (SUM(IF(isIRI(?member), 0, 1)) = 0)\nORDER BY")
    ],
    "is_iri_in_body": [IN_BODY],
    "identity_projection": [("SELECT DISTINCT ?member WHERE", f"SELECT DISTINCT ?member {IDENTITY_PROJECTION} WHERE")],
}


def tampered(request: dict[str, object], replacements: list[tuple[str, str]]) -> str:
    query = compile_request(METRICS, SOURCES, request).query
    for old, new in replacements:
        assert query.count(old) == 1
        query = query.replace(old, new)
    return query


def test_guard_query_count_identity_aggregate_and_member_order_are_admitted() -> None:
    count = compile_request(METRICS, SOURCES, COUNT)
    members = compile_request(METRICS, SOURCES, MEMBERS)
    assert IDENTITY_PROJECTION in count.query and MEMBER_ORDER in members.query
    guard_query(count.query, count.source, "count")
    guard_query(members.query, members.source, "members")


@pytest.mark.parametrize("mutation", sorted(TAMPERED_COUNT))
def test_guard_query_tampered_count_projection_is_refused(mutation: str) -> None:
    query = tampered(COUNT, TAMPERED_COUNT[mutation])
    with pytest.raises(AdmissionError) as caught:
        guard_query(query, compile_request(METRICS, SOURCES, COUNT).source, "count")
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "unsupported_query")


@pytest.mark.parametrize("mutation", sorted(TAMPERED_MEMBERS))
def test_guard_query_tampered_member_order_or_identity_check_is_refused(mutation: str) -> None:
    query = tampered(MEMBERS, TAMPERED_MEMBERS[mutation])
    with pytest.raises(AdmissionError) as caught:
        guard_query(query, compile_request(METRICS, SOURCES, MEMBERS).source, "members")
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "unsupported_query")
