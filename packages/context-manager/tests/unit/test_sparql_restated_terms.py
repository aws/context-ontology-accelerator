# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Parent triples can be absent or only partly restated, including inside negations."""

from unittest.mock import AsyncMock

import pytest
from coa_serve.tier2.sparql import stored_terms
from rdflib import Graph

from .test_sparql_stored_terms import (
    _GENRE,
    _HAS,
    _HIERARCHY,
    _NETWORK,
    _O,
    _PARENT_QUERY,
    _resolve,
    _strategy,
    _translation,
)

pytestmark = pytest.mark.unit

_PARTIAL = "ex:h1 ex:hasInterest ex:a1 ; ex:hasGenreInterest ex:a1 . ex:h2 ex:hasGenreInterest ex:a2 ."
_CHILD_ONLY = "ex:h1 ex:hasGenreInterest ex:a1 ."
_AFFINITY = _O + "Affinity"


def _graph(triples: str = _PARTIAL) -> Graph:
    return Graph().parse(data=f"@prefix ex: <{_O}> . {triples}", format="turtle")


def _ask(graph: Graph):
    async def presence(kind, iri):
        return bool(graph.query(stored_terms.ask_text(kind, iri)).askAnswer)

    return presence


async def test_partial_parent_is_reported_only_with_an_explicit_counterexample_check():
    ask = _ask(_graph())
    assert await stored_terms.unstored_terms(_PARENT_QUERY, _HIERARCHY, ask) == []

    async def counterexample(kind, iri, parent):
        return bool(_graph().query(stored_terms.ask_text(kind, iri, parent)).askAnswer)

    (found,) = await stored_terms.unstored_terms(_PARENT_QUERY, _HIERARCHY, ask, restated=counterexample)
    assert found.partial is True and found.stored_children == (_GENRE,)
    assert f"<{_HAS}>" in found.hint() and f"<{_GENRE}>" in found.hint()


async def test_unknown_restatement_does_not_claim_missing_data():
    unknown = AsyncMock(return_value=None)
    assert await stored_terms.unstored_terms(_PARENT_QUERY, _HIERARCHY, _ask(_graph()), restated=unknown) == []


async def test_query_already_naming_every_stored_child_needs_no_parent_rewrite():
    sparql = f"SELECT ?h WHERE {{ ?h (<{_HAS}>|<{_GENRE}>) ?a }}"
    assert await stored_terms.unstored_terms(sparql, {_HAS: (_GENRE,)}, _ask(_graph(_CHILD_ONLY))) == []


@pytest.mark.parametrize(
    "pattern",
    [
        f"FILTER NOT EXISTS {{ ?h <{_HAS}> ?a }}",
        f"FILTER (!EXISTS {{ ?h <{_HAS}> ?a }})",
        f"MINUS {{ ?h <{_HAS}> ?a }}",
    ],
    ids=["not_exists", "negated_exists", "minus"],
)
async def test_parent_inside_negation_is_found_and_feedback_preserves_negation(pattern):
    sparql = f"SELECT ?h WHERE {{ ?h <{_O}name> ?n . {pattern} }}"
    (found,) = await stored_terms.unstored_terms(sparql, {_HAS: (_GENRE,)}, _ask(_graph(_CHILD_ONLY)))
    assert found.negated is True
    assert "Negate" in found.hint() and "COUNT(DISTINCT" not in found.hint()


@pytest.mark.parametrize(
    ("sparql", "classes"),
    [
        (f"SELECT ?x WHERE {{ VALUES ?type {{ <{_AFFINITY}> }} ?x a ?type }}", frozenset({_AFFINITY})),
        (
            f"SELECT ?x WHERE {{ ?x a ?type . "
            f"{{ SELECT ?label WHERE {{ VALUES ?type {{ <{_AFFINITY}> }} ?s <{_O}name> ?label }} }} }}",
            frozenset(),
        ),
    ],
    ids=["values_bound_type_is_found", "values_in_a_subquery_do_not_bind_an_unrelated_outer_type_variable"],
)
def test_values_bound_types(sparql, classes):
    assert stored_terms.query_terms(sparql)[1] == classes


@pytest.mark.parametrize(
    ("kind", "graph", "child", "parent"),
    [
        ("property", _graph(), _GENRE, _HAS),
        ("class", _graph("ex:a1 a ex:Parent, ex:Child . ex:a2 a ex:Child ."), _O + "Child", _O + "Parent"),
    ],
    ids=["property", "class"],
)
def test_restatement_query_checks_matching_subject_and_object_and_is_sample_bounded(kind, graph, child, parent):
    assert graph.query(stored_terms.ask_text(kind, child, parent)).askAnswer is True
    text = stored_terms.ask_text(kind, child, parent, sample=1)
    assert "LIMIT 1" in text and "FILTER NOT EXISTS" in text
    assert "LIMIT" in stored_terms.size_text(kind, child)


async def test_strategy_restatement_is_off_by_default_and_confined_when_enabled(monkeypatch):
    monkeypatch.setenv("NEPTUNE_ENDPOINT", "platform.cluster-xyz.us-east-1.neptune.amazonaws.com")
    present = {_HAS: True, _GENRE: True, _NETWORK: False}
    strategy, translator, client = _strategy([_translation(_PARENT_QUERY)], present)
    assert (await _resolve(strategy))[0] is not None
    assert translator.translate.await_count == 1
    assert all("FILTER NOT EXISTS" not in call.args[0] for call in client.ask.await_args_list)

    monkeypatch.setenv("SERVE_SPARQL_RESTATED_CHECK", "true")
    union = f"SELECT ?h WHERE {{ ?h (<{_HAS}>|<{_GENRE}>) ?a }}"
    strategy, translator, client = _strategy([_translation(_PARENT_QUERY), _translation(union)], present)
    assert (await _resolve(strategy))[0] is not None
    assert translator.translate.await_count == 2
    probes = [call.args[0] for call in client.ask.await_args_list if "FILTER NOT EXISTS" in call.args[0]]
    assert probes and all("FROM <http://example.org/data>" in query for query in probes)
    sizes = [call for call in client.query.await_args_list if "COUNT(*)" in call.args[0]]
    assert sizes and all(
        "FROM <http://example.org/data>" in call.args[0] and call.kwargs == {"max_results": 1} for call in sizes
    )
