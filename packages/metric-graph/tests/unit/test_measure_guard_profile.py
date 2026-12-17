# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Measure guard profile negatives (the measures spec's cases and the join/OPTIONAL forms):
each final query outside the registered shapes refuses at the guard with the final-query profile code
(final_query_shape),
and scope violations keep their stable codes."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from measure_support import AMOUNT, PRODUCT, request, write_fixture

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_models import MeasureCompiled
from coa_metric_graph.measure_runtime import compile_measure
from coa_metric_graph.models import AdmissionError


def compiled(tmp_path: Path, metric: str, group_by: str | None = None) -> MeasureCompiled:
    metrics, sources, catalog = write_fixture(tmp_path)
    return compile_measure(metrics, sources, catalog, request(metric, group_by=group_by))


def refusal(item: MeasureCompiled, query: str) -> tuple[str, str]:
    assert query != item.query, "the mutation must change the query"
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    payload = caught.value.payload
    return payload.stage, getattr(payload, "pending", payload.code)


def test_every_compiled_shape_passes_its_own_guard(tmp_path: Path) -> None:
    for metric, group_by in [
        ("sum_amount", None),
        ("min_amount", None),
        ("order_count", None),
        ("product_count", None),
        ("avg_amount", "region"),
        ("max_amount", "region"),
        ("order_count", "region"),
        ("member_count", "region"),
    ]:
        item = compiled(tmp_path, metric, group_by)
        guard_measure_query(item.query, item.spec, item.source)


V5 = (
    "DATATYPE(?v) IN (<http://www.w3.org/2001/XMLSchema#decimal>) && "
    'REGEX(STR(?v), "^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$")'
)
FM = "https://example.test/fm/"
UNGROUPED_MUTATIONS = {
    "aggregate on a non-value variable": lambda q: q.replace("COUNT(?v) AS ?n", "COUNT(?member) AS ?n"),
    "HAVING": lambda q: q.replace("\nLIMIT 1", "\nHAVING (SUM(?v) > 0)\nLIMIT 1"),
    "SUM(DISTINCT ?v)": lambda q: q.replace(
        "(SUM(IF(isNumeric(?v), ?v, 0)) AS ?sum)", "(SUM(DISTINCT IF(isNumeric(?v), ?v, 0)) AS ?sum)"
    ),
    "NOT EXISTS": lambda q: q.replace("FILTER EXISTS", "FILTER NOT EXISTS"),
    "nested EXISTS": lambda q: q.replace(
        "FILTER EXISTS { ", "FILTER EXISTS { FILTER EXISTS { ?member <https://example.test/fm/schema/placed> ?x . } "
    ),
    "EXISTS shares a non-member variable": lambda q: re.sub(r"\?c0_v0\b", "?f", q),
    "author subquery": lambda q: q.replace(
        "GRAPH <https://example.test/fm/graph> {",
        "{ SELECT ?member ?f ?v WHERE { GRAPH <https://example.test/fm/graph> {",
    ).replace("\n  }\n}\nLIMIT 1", "\n  } } }\n}\nLIMIT 1"),
    "isNumeric validity instead of v5": lambda q: q.replace(V5, "isNumeric(?v)"),
    "extra measure path triple": lambda q: q.replace("?f <" + AMOUNT, "?f <" + PRODUCT + "> ?p . ?f <" + AMOUNT),
    "DISTINCT projection": lambda q: q.replace("SELECT (", "SELECT DISTINCT (", 1),
    "ORDER BY in an ungrouped read": lambda q: q.replace("\nLIMIT 1", "\nORDER BY ?sum\nLIMIT 1"),
}


@pytest.mark.parametrize("name", sorted(UNGROUPED_MUTATIONS))
def test_ungrouped_profile_negatives_refuse_at_the_guard(tmp_path: Path, name: str) -> None:
    item = compiled(tmp_path, "sum_amount")
    stage, code = refusal(item, UNGROUPED_MUTATIONS[name](item.query))
    assert (stage, code) == ("guard", "final_query_shape")


GROUPED_MUTATIONS = {
    "subselect with an inner LIMIT": lambda q: q.replace("GROUP BY ?d }", "GROUP BY ?d LIMIT 5 }"),
    "total over a differing pattern": lambda q: q.replace("?t_f <" + AMOUNT + "> ?t_v .", "", 1),
    "a third subselect": lambda q: q.replace(
        "  UNION\n",
        "  UNION\n  { { SELECT (COUNT(DISTINCT ?z_f) AS ?zFacts) WHERE { ?member <"
        + AMOUNT
        + "> ?z_f } } }\n  UNION\n",
    ),
    "total over another aggregate": lambda q: q.replace(
        "(COUNT(DISTINCT ?t_f) AS ?allFacts)", "(SUM(?t_v) AS ?allFacts)"
    ),
    "second dimension": lambda q: q.replace("GROUP BY ?d }", "GROUP BY ?d ?f }"),
    "ORDER BY on a cell": lambda q: q.replace("ORDER BY ?d", "ORDER BY ?sum"),
    "join form instead of UNION": lambda q: q.replace("  UNION\n", ""),
    "OPTIONAL grouped side": lambda q: q.replace("  UNION\n  { {", "  OPTIONAL { {"),
    "total counts a different variable": lambda q: q.replace(
        "(COUNT(DISTINCT ?t_f) AS ?allFacts)", "(COUNT(DISTINCT ?t_v) AS ?allFacts)"
    ),
    "anyFacts keeps the dimension triple": lambda q: q.replace(
        "?a_f <" + AMOUNT + "> ?a_v .",
        "?a_f <" + AMOUNT + "> ?a_v . ?member <https://example.test/fm/schema/region> ?a_d .",
    ),
}


@pytest.mark.parametrize("name", sorted(GROUPED_MUTATIONS))
def test_grouped_profile_negatives_refuse_at_the_guard(tmp_path: Path, name: str) -> None:
    item = compiled(tmp_path, "sum_amount", "region")
    stage, code = refusal(item, GROUPED_MUTATIONS[name](item.query))
    assert (stage, code) == ("guard", "final_query_shape")


MEMBER_MUTATIONS = {
    "EXISTS node": lambda q: q.replace(
        "?member <https://example.test/fm/schema/region> ?d .",
        f"?member <{FM}schema/region> ?d . FILTER EXISTS {{ ?member <{FM}schema/placed> ?o }}",
    ),
    "total omits a segment triple": lambda q: re.sub(r"\?t_c0_v0 <[^>]+> <[^>]+> \.", "", q, count=1),
    "total adds a triple": lambda q: q.replace(
        "AS ?allInvalid) WHERE { GRAPH <https://example.test/fm/graph> { ",
        f"AS ?allInvalid) WHERE {{ GRAPH <{FM}graph> {{ ?member <{FM}schema/placed> ?t_o . ",
    ),
    "total over a different aggregate": lambda q: q.replace(
        "(COUNT(DISTINCT ?member) AS ?allMembers)", "(COUNT(?member) AS ?allMembers)"
    ),
    "a third subselect": lambda q: q.replace(
        "  UNION\n",
        "  UNION\n  { { SELECT (COUNT(DISTINCT ?member) AS ?more) WHERE { ?member <" + AMOUNT + "> ?x } } }\n  UNION\n",
    ),
}


@pytest.mark.parametrize("name", sorted(MEMBER_MUTATIONS))
def test_member_count_profile_negatives_refuse_at_the_guard(tmp_path: Path, name: str) -> None:
    item = compiled(tmp_path, "member_count", "region")
    stage, code = refusal(item, MEMBER_MUTATIONS[name](item.query))
    assert (stage, code) == ("guard", "final_query_shape")


def test_scope_violations_keep_their_established_codes(tmp_path: Path) -> None:
    item = compiled(tmp_path, "sum_amount")
    assert refusal(item, item.query.replace("fm/graph>", "fm/other>")) == ("guard", "graph_scope")
    variable = item.query.replace(f"<{AMOUNT}>", "?anyPredicate")
    assert variable != item.query and refusal(item, variable) == ("guard", "predicate_scope")
    assert refusal(item, item.query.replace("LIMIT 1", "LIMIT 2")) == ("guard", "resource_limit")
    grouped = compiled(tmp_path, "sum_amount", "region")
    assert refusal(grouped, grouped.query.replace("LIMIT 1003", "LIMIT 5000")) == ("guard", "resource_limit")
