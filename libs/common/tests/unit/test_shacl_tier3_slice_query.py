# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Tier-3 slice query, run as text through rdflib's SPARQL engine.

Fake graph clients return canned rows and never evaluate the query, so they
cannot see its cost. These tests build the real query text with
``Tier3GraphToRdf._build_construct`` and run it on a named-graph ``Dataset``:
the rows must be exactly the namespace's instance triples (no cross product),
and the time must grow about linearly with the namespace.
"""

from __future__ import annotations

import time

import pytest
from coa_common.shacl.tier3_graph_to_rdf import Tier3GraphToRdf
from rdflib import RDF, Dataset, Literal, URIRef

pytestmark = pytest.mark.unit

EX = "https://example.org/t#"
PREFIX = "https://ontology-workbench.local/ns"
GRAPH = URIRef(f"{PREFIX}/o1")
TRUSTS = 50

# The query body before the fix: each branch BINDs ?s from an outer ?subj.
_OLD_BODY = """    ?subj a ?cls .
    {
      BIND(?subj AS ?s)
      ?s ?p ?o .
    } UNION {
      ?subj ?edge ?mid .
      FILTER(isIRI(?mid))
      BIND(?mid AS ?s)
      ?s ?p ?o .
    }"""
_NEW_BODY = """    {
      ?s a ?cls .
      ?s ?p ?o .
    } UNION {
      ?subj a ?cls .
      ?subj ?edge ?s .
      FILTER(isIRI(?s))
      ?s ?p ?o .
    }"""


def _dataset(instances: int, *, orphan: bool = False) -> Dataset:
    """``instances`` typed requests, each with two literals and an edge to one of 50 trusts."""
    ds = Dataset()
    g = ds.graph(GRAPH)
    for i in range(instances):
        req = URIRef(f"{EX}req{i}")
        g.add((req, RDF.type, URIRef(EX + "Request")))
        g.add((req, URIRef(EX + "amount"), Literal(i)))
        g.add((req, URIRef(EX + "label"), Literal(f"request {i}")))
        g.add((req, URIRef(EX + "fromTrust"), URIRef(f"{EX}trust{i % TRUSTS}")))
    for j in range(min(instances, TRUSTS)):
        g.add((URIRef(f"{EX}trust{j}"), URIRef(EX + "permitsTuition"), Literal(j % 2 == 0)))
    if orphan:
        # Untyped and unreferenced: not part of any instance's neighbourhood.
        g.add((URIRef(EX + "orphan"), URIRef(EX + "note"), Literal("not an instance")))
    return ds


def _query(graph_iris: list[str] | None = None) -> str:
    builder = Tier3GraphToRdf(None, max_triples=1_000_000)  # type: ignore[arg-type]
    return builder._build_construct(PREFIX, graph_iris)


def _instance_triple_count(instances: int) -> int:
    return 4 * instances + min(instances, TRUSTS)


@pytest.mark.parametrize("graph_iris", [[str(GRAPH)], None], ids=["constant-graph", "prefix-filter"])
@pytest.mark.parametrize("instances", [500, 2000])
def test_slice_rows_equal_the_instance_triples(instances, graph_iris):
    ds = _dataset(instances, orphan=True)
    rows = list(ds.query(_query(graph_iris)))
    assert len(rows) == _instance_triple_count(instances)
    assert len(set(rows)) == len(rows)
    assert (URIRef(EX + "orphan"), URIRef(EX + "note"), Literal("not an instance")) not in set(rows)


def test_slice_returns_the_same_triples_as_before_on_small_data():
    ds = _dataset(20)
    new = set(ds.query(_query([str(GRAPH)])))
    old_query = _query([str(GRAPH)]).replace(_NEW_BODY, _OLD_BODY)
    assert old_query != _query([str(GRAPH)])
    old = set(ds.query(old_query))
    assert new == old
    assert len(new) == _instance_triple_count(20)


def _best_time(ds: Dataset, query: str, runs: int = 3) -> float:
    best = float("inf")
    for _ in range(runs):
        start = time.perf_counter()
        list(ds.query(query))
        best = min(best, time.perf_counter() - start)
    return best


def test_slice_time_grows_about_linearly():
    """4x the instances must cost well under 16x (a cross product) the time."""
    query = _query([str(GRAPH)])
    small = _best_time(_dataset(500), query)
    large = _best_time(_dataset(2000), query)
    assert large / small < 8, f"500: {small:.3f}s, 2000: {large:.3f}s"
