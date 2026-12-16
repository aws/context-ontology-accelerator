# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Neptune is told the deadline the executor waits for, so a query nobody waits for stops on the server too."""

from __future__ import annotations

import pytest

from coa_metric_graph.neptune_executor import NEPTUNE_HINTS, with_join_order, with_query_timeout, without_query_hints

pytestmark = pytest.mark.unit


def test_a_text_without_a_where_group_is_sent_as_it_is() -> None:
    assert with_query_timeout("ASK {}", 5) == "ASK {}"


def test_the_hint_leads_the_outer_group_of_a_compiled_segment_count() -> None:
    # the shape the metric compiler produces: GRAPH scope, FILTER EXISTS / NOT EXISTS, GROUP BY, LIMIT
    text = (
        "SELECT ?member (SUM(IF(isIRI(?member), 0, 1)) AS ?invalid) WHERE {\n  GRAPH <http://g> {\n"
        "    ?member <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://c> .\n"
        '    FILTER EXISTS { ?member <http://p> ?v . FILTER (?v = "WHERE {") }\n'
        "    FILTER NOT EXISTS { ?member <http://p> ?w }\n  }\n}\nGROUP BY ?member\nLIMIT 6"
    )
    sent = with_query_timeout(text, 29.5)
    head, _, rest = sent.partition("WHERE {")
    assert rest.startswith(f" <{NEPTUNE_HINTS}Query> <{NEPTUNE_HINTS}queryTimeout> 29500 .")
    assert sent.count("queryTimeout") == 1 and head == "SELECT ?member (SUM(IF(isIRI(?member), 0, 1)) AS ?invalid) "


def test_an_engine_without_hints_reads_the_text_as_it_was_checked() -> None:
    text = "SELECT ?m WHERE { GRAPH <http://g> { ?m <http://p> ?v } } LIMIT 1"
    stripped = without_query_hints(with_query_timeout(text, 12))
    assert " ".join(stripped.split()) == " ".join(text.split())  # the same text, whatever its whitespace


ANCHORED = (
    "SELECT (COUNT(*) AS ?n) WHERE {\n  GRAPH <http://g> {\n"
    "    { SELECT DISTINCT ?member WHERE { ?n_c0_v0 <http://p> <http://k> . ?member <http://q> ?n_c0_v0 . } }\n"
    "    ?member <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://c> .\n"
    "    FILTER EXISTS { ?member <http://q> ?c0_v0 . ?c0_v0 <http://p> <http://k> . }\n  }\n}\nLIMIT 1"
)
ORDERED = f'<{NEPTUNE_HINTS}Query> <{NEPTUNE_HINTS}joinOrder> "Ordered" .'


def test_an_anchored_read_is_joined_in_written_order() -> None:
    """Neptune otherwise plans the anchor after a scan of every member of the class (110 s timeouts measured)."""
    sent = with_query_timeout(with_join_order(ANCHORED, anchored=True), 110)
    head, _, rest = sent.partition("WHERE {")
    assert (
        sent.count("joinOrder") == 1 and ORDERED in rest.split("GRAPH")[0] and "queryTimeout" in rest.split("GRAPH")[0]
    )
    assert " ".join(without_query_hints(sent).split()) == " ".join(ANCHORED.split())


@pytest.mark.parametrize(
    "text",
    [
        "SELECT ?m WHERE { GRAPH <http://g> { ?m <http://p> ?v } } LIMIT 1",  # no anchor
        "SELECT DISTINCT ?member WHERE { GRAPH <http://g> { ?member <http://p> ?v } } LIMIT 1",  # a members read
        "ASK {}",
        ANCHORED,  # the anchor's shape, but the compiled spec has no anchor
    ],
)
def test_a_read_without_a_compiled_anchor_keeps_the_planner_s_order(text: str) -> None:
    assert with_join_order(text, anchored=False) == text


def test_a_string_literal_shaped_like_an_anchor_does_not_add_the_hint() -> None:
    """The decision is the compiled spec's anchor, not a search of the text a parameter value can write into."""
    text = (
        "SELECT ?m WHERE { GRAPH <http://g> { ?m <http://p> ?v . "
        'FILTER (?v = "GRAPH <http://g> { { SELECT DISTINCT ?member WHERE {") } } LIMIT 1'
    )
    assert with_join_order(text, anchored=False) == text


def test_an_anchorless_text_is_sent_unchanged_even_when_anchored() -> None:
    assert with_join_order("ASK {}", anchored=True) == "ASK {}"
