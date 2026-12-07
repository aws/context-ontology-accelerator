# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every query the Neptune executor sends carries Neptune's server-side queryTimeout, and only ours.

The client deadline does not stop the engine, so the hint makes Neptune abort the query itself, before the client
gives up. The firewall refuses a final query that names any Neptune query hint, so the executor's is the only one.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from neptune_support import HINTS, timeout_ms, untimed
from rdflib import Literal, URIRef
from rdflib.plugins.sparql.parserutils import CompValue

from coa_metric_graph import neptune_executor
from coa_metric_graph.admission import load_sources
from coa_metric_graph.models import AdmissionError, Source
from coa_metric_graph.neptune_executor import HttpResponse, NeptuneExecutor
from coa_metric_graph.query_firewall import check_final_query
from coa_metric_graph.remote_engine import engine_rows
from coa_metric_graph.sparql_parsing import query_algebra

AFFINITY = Path(__file__).resolve().parents[1] / "fixtures" / "affinity" / "prototype"
GRAPH = "https://example.test/affinity/graph"
SCHEMA = "https://example.test/affinity/schema/"
ENDPOINT = "https://coa-g9-acceptance.cluster-example.us-west-2.neptune.amazonaws.com:8182"
SELECT = f"SELECT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?member <{SCHEMA}dma> ?d . }} }}"
COUNT = (
    f"SELECT (COUNT(DISTINCT ?member) AS ?count) WHERE {{ GRAPH <{GRAPH}> {{ ?member <{SCHEMA}dma> ?d . "
    f'FILTER (?d != "{{x}}") }} }}'
)
EMPTY = b'{"head": {"vars": ["member"]}, "results": {"bindings": []}}'
HINT = (URIRef(HINTS + "Query"), URIRef(HINTS + "queryTimeout"))


@pytest.fixture
def source() -> Source:
    return load_sources(AFFINITY / "sources.json")["affinity"]


def sent(query: str, source: Source, timeout_seconds: float = 7.5) -> str:
    posted: list[bytes] = []

    def http(url: str, body: bytes, headers: Mapping[str, str], timeout: float) -> HttpResponse:
        posted.append(body)
        return HttpResponse(200, EMPTY)

    run = NeptuneExecutor(endpoint=ENDPOINT, region="us-west-2", http=http, signer=lambda u, b, h: dict(h))
    engine_rows(query, source.model_copy(update={"timeout_seconds": timeout_seconds}), run)
    [body] = posted
    return parse_qs(body.decode("ascii"), strict_parsing=True)["query"][0]


def outer_hints(node: object, inside_graph: bool = False) -> list[tuple[bool, object]]:
    """Each timeout hint triple in the algebra, with whether it sits inside a GRAPH block."""
    found: list[tuple[bool, object]] = []
    if isinstance(node, CompValue):
        if node.name == "BGP":
            found += [(inside_graph, t[2]) for t in node.get("triples") or [] if tuple(t[:2]) == HINT]
        inside_graph = inside_graph or node.name == "Graph"
        for value in node.values():
            found += outer_hints(value, inside_graph)
    elif isinstance(node, (list, tuple)):
        for item in node:
            found += outer_hints(item, inside_graph)
    return found


@pytest.mark.parametrize("query", [SELECT, COUNT])
def test_the_sent_query_is_the_guarded_text_plus_one_timeout_in_its_where_group(query: str, source: Source) -> None:
    text = sent(query, source)
    assert untimed(text) == query
    assert outer_hints(query_algebra(text)) == [(False, Literal(timeout_ms(text)))]


@pytest.mark.parametrize(("deadline", "expected"), [(7.5, 6500), (25.0, 24000), (1.0, 500), (0.2, 100)])
def test_the_engine_gives_up_before_the_client_deadline(deadline: float, expected: int, source: Source) -> None:
    assert timeout_ms(sent(SELECT, source, deadline)) == expected
    assert neptune_executor.server_timeout_ms(deadline) == expected < deadline * 1000


@pytest.mark.parametrize(
    "query",
    [
        f"PREFIX hint: <{HINTS}> SELECT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?member <{SCHEMA}dma> ?d . }} }}",
        f"SELECT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?member <{SCHEMA}dma> <{HINTS}Query> . }} }}",
        "PREFIX n: <http://aws.amazon.com/neptune/vocab/v01/> SELECT ?member WHERE { GRAPH <"
        + GRAPH
        + f"> {{ ?member <{SCHEMA}dma> n:QueryHints\\#Query . }} }}",
        f"SELECT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?member <{SCHEMA}dma> <{HINTS.upper()}QUERY> . }} }}",
    ],
    ids=["prefix", "iri", "split-prefix", "case"],
)
def test_a_final_query_that_names_a_neptune_hint_is_refused(query: str, source: Source) -> None:
    with pytest.raises(AdmissionError) as error:
        check_final_query(query, source)
    assert (error.value.payload.stage, error.value.payload.code) == ("guard", "unsupported_query")


@pytest.mark.parametrize("ordered", [False, True], ids=["timeout", "timeout-and-join-order"])
def test_hints_placed_in_an_inner_select_are_refused_before_submission(source: Source, monkeypatch, ordered) -> None:
    subquery = f"SELECT DISTINCT ?member WHERE {{ ?member <{SCHEMA}dma> ?d }}"
    query = (
        f"SELECT ?member WHERE {{ GRAPH <{GRAPH}> {{ {{ {subquery} }} }} }}"
        if ordered
        else f"SELECT ?member WHERE {{ {{ {SELECT} }} }}"
    )
    assert neptune_executor.needs_join_order(query) is ordered
    inner = query.index("{", query.index("SELECT", 1))
    monkeypatch.setattr(neptune_executor, "where_group", lambda _: inner)
    with pytest.raises(AdmissionError, match="hint|timeout"):
        sent(query, source)


def test_a_where_group_that_cannot_take_the_hint_is_never_sent() -> None:
    with pytest.raises(AdmissionError) as error:
        neptune_executor.timed("SELECT ?member WHERE", 1000)
    assert (error.value.payload.stage, error.value.payload.code) == ("guard", "unsupported_query")
