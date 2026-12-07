# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Measure guard bypass corpus: federation, graph and dataset tricks, property paths, VALUES, subqueries, hints and
untrusted predicates spliced into a compiled measure query all refuse at the guard, for each read form.

A respelling that reads as the same query (a prefixed graph name, a comment) is admitted only because its parsed
algebra is the compiled query's own.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from measure_support import CUSTOMER, GRAPH, RDF_TYPE, SCHEMA, request, write_fixture

from coa_metric_graph.measure_guard import guard_measure_query, normalized
from coa_metric_graph.measure_models import MeasureCompiled
from coa_metric_graph.measure_runtime import compile_measure
from coa_metric_graph.models import AdmissionError
from coa_metric_graph.sparql_parsing import query_algebra

AMOUNT = f"<{SCHEMA}amount>"
SECRET = f"<{SCHEMA}secret>"
UNITS = f"<{SCHEMA}units>"
HINTS = "http://aws.amazon.com/neptune/vocab/v01/QueryHints#"
MEMBER_TRIPLE = f"?member <{RDF_TYPE}> <{CUSTOMER}> ."  # in every read form
READS = [
    ("sum_amount", None),
    ("sum_amount", "region"),
    ("order_count", None),
    ("avg_amount", "region"),
    ("member_count", "region"),
]


def after_member(extra: str) -> Callable[[str], str]:
    return lambda q: q.replace(MEMBER_TRIPLE, f"{MEMBER_TRIPLE} {extra}", 1)


def member_predicate(path: str) -> Callable[[str], str]:
    return lambda q: q.replace(MEMBER_TRIPLE, f"?member {path} <{CUSTOMER}> .", 1)


MUTATIONS: dict[str, Callable[[str], str]] = {
    "SERVICE": after_member(f"SERVICE <http://x.test/> {{ ?f {AMOUNT} ?v }}"),
    "service in lower case": after_member(f"service <http://x.test/> {{ ?f {AMOUNT} ?v }}"),
    "SERVICE SILENT to a variable": after_member(f"SERVICE SILENT ?endpoint {{ ?f {AMOUNT} ?v }}"),
    "SERVICE spelled with a codepoint escape": after_member(f"\\u0053ERVICE <http://x.test/> {{ ?f {AMOUNT} ?v }}"),
    "SERVICE inside OPTIONAL": after_member(f"OPTIONAL {{ SERVICE <http://x.test/> {{ ?f {AMOUNT} ?v }} }}"),
    "SERVICE inside EXISTS": lambda q: q.replace(
        "FILTER EXISTS { ", f"FILTER EXISTS {{ SERVICE <http://x.test/> {{ ?member {UNITS} ?z }} ", 1
    ),
    "GRAPH variable": lambda q: q.replace(f"GRAPH <{GRAPH}>", "GRAPH ?g"),
    "GRAPH with a trailing hash": lambda q: q.replace(f"GRAPH <{GRAPH}>", f"GRAPH <{GRAPH}#>"),
    "GRAPH in another case": lambda q: q.replace(f"GRAPH <{GRAPH}>", f"GRAPH <{GRAPH.upper()}>"),
    "a second GRAPH inside": after_member(f"GRAPH <{GRAPH}> {{ ?member {UNITS} ?z }}"),
    "FROM": lambda q: q.replace(" WHERE {", f" FROM <{GRAPH}> WHERE {{", 1),
    "FROM NAMED": lambda q: q.replace(" WHERE {", f" FROM NAMED <{GRAPH}> WHERE {{", 1),
    "alternative path to an untrusted predicate": member_predicate(f"<{RDF_TYPE}>|{SECRET}"),
    "alternative path of trusted predicates": member_predicate(f"<{RDF_TYPE}>|{UNITS}"),
    "inverse path": lambda q: q.replace(MEMBER_TRIPLE, f"<{CUSTOMER}> ^<{RDF_TYPE}> ?member .", 1),
    "zero or more path": member_predicate(f"<{RDF_TYPE}>*"),
    "negated property set": member_predicate(f"!{UNITS}"),
    "variable predicate": member_predicate("?anything"),
    "VALUES after the query": lambda q: q.rstrip() + " VALUES ?member { <urn:x> }",
    "VALUES inside the pattern": after_member("VALUES ?v { 1 }"),
    "subquery inside the pattern": after_member(f"{{ SELECT ?member WHERE {{ ?member {SECRET} ?z }} }}"),
    "OPTIONAL untrusted predicate": after_member(f"OPTIONAL {{ ?member {SECRET} ?z }}"),
    "MINUS untrusted predicate": after_member(f"MINUS {{ ?member {SECRET} ?z }}"),
    "NOT EXISTS untrusted predicate": after_member(f"FILTER NOT EXISTS {{ ?member {SECRET} ?z }}"),
    "NOT EXISTS trusted predicate": after_member(f"FILTER NOT EXISTS {{ ?member {UNITS} ?z }}"),
    "EXISTS widened with an untrusted predicate": lambda q: q.replace(
        "FILTER EXISTS { ", f"FILTER EXISTS {{ ?member {SECRET} ?z . ", 1
    ),
    "BIND an untrusted IRI": after_member(f"BIND({SECRET} AS ?z)"),
    "FILTER on an untrusted IRI": after_member(f"FILTER(?v != {SECRET})"),
    "engine hint": after_member(f"<{HINTS}Query> <{HINTS}queryTimeout> 1 ."),
}
INSIDE_A_SEGMENT = {"SERVICE inside EXISTS", "EXISTS widened with an untrusted predicate"}
NON_SELECT = {
    "DESCRIBE": f"DESCRIBE ?m WHERE {{ GRAPH <{GRAPH}> {{ ?m {AMOUNT} ?v }} }}",
    "CONSTRUCT": f"CONSTRUCT {{ ?m {AMOUNT} ?v }} WHERE {{ GRAPH <{GRAPH}> {{ ?m {AMOUNT} ?v }} }}",
    "ASK": f"ASK {{ GRAPH <{GRAPH}> {{ ?m {AMOUNT} ?v }} }}",
    "update smuggled after the query": "SELECT * WHERE { ?s ?p ?o } ; DROP ALL",
}


def compiled(tmp_path: Path, metric: str, group_by: str | None) -> MeasureCompiled:
    metrics, sources, catalog = write_fixture(tmp_path)
    return compile_measure(metrics, sources, catalog, request(metric, group_by=group_by))


def assert_refused_at_the_guard(query: str, item: MeasureCompiled) -> None:
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    assert caught.value.payload.stage == "guard"


@pytest.mark.parametrize(("metric", "group_by"), READS)
@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_a_spliced_pattern_refuses_at_the_guard(tmp_path: Path, metric: str, group_by: str | None, name: str) -> None:
    item = compiled(tmp_path, metric, group_by)
    query = MUTATIONS[name](item.query)
    if name in INSIDE_A_SEGMENT and "FILTER EXISTS" not in item.query:
        pytest.skip("this read form has no segment")
    assert query != item.query, "the mutation must change the query"
    assert_refused_at_the_guard(query, item)


@pytest.mark.parametrize("name", sorted(NON_SELECT))
def test_another_query_form_refuses_at_the_guard(tmp_path: Path, name: str) -> None:
    assert_refused_at_the_guard(NON_SELECT[name], compiled(tmp_path, "sum_amount", None))


RESPELLINGS: dict[str, Callable[[str], str]] = {
    "prefixed graph name": lambda q: (
        "PREFIX fm: <https://example.test/fm/> " + q.replace(f"GRAPH <{GRAPH}>", "GRAPH fm:graph")
    ),
    "comment after the measure triple": after_member("# SERVICE <http://x.test/> { }\n"),
}


@pytest.mark.parametrize(("metric", "group_by"), READS)
@pytest.mark.parametrize("name", sorted(RESPELLINGS))
def test_a_respelling_is_admitted_only_as_the_same_query(
    tmp_path: Path, metric: str, group_by: str | None, name: str
) -> None:
    item = compiled(tmp_path, metric, group_by)
    query = RESPELLINGS[name](item.query)
    assert query != item.query
    assert normalized(query_algebra(query)) == normalized(query_algebra(item.query))
    guard_measure_query(query, item.spec, item.source)
