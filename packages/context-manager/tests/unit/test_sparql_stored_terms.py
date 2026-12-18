# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A graph store does not infer: a query on a parent property or class the data does not hold must not answer 0.

Fixture: an ontology whose ``hasInterest`` has the sub-properties ``hasGenreInterest`` / ``hasNetworkAffinity``,
with A-Box data stored only on the sub-properties — the shape of a real customer graph, where the parent query
answered 0 instead of the true count.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, create_autospec

import pytest
from coa_serve.clients.neptune import NeptuneGraphClient
from coa_serve.tier2.ontop.nl_to_sparql import TranslationResult
from coa_serve.tier2.ontop.tbox_context import TBoxContext, TBoxContextBuilder
from coa_serve.tier2.sparql import strategy as strategy_module
from coa_serve.tier2.sparql.stored_terms import descendants, query_terms, unstored_terms
from coa_serve.tier2.sparql.strategy import SparqlStrategy
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector
from rdflib import Graph
from structlog.testing import capture_logs

from .sparql_fakes import graph_source, platform_neptune, stored_term_strategy  # noqa: F401 - pytest fixture

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("platform_neptune")]

_O = "http://example.org/o#"
_HAS = _O + "hasInterest"
_GENRE = _O + "hasGenreInterest"
_NETWORK = _O + "hasNetworkAffinity"
_AFF = _O + "Affinity"
_GAFF = _O + "GenreInterest"
_HIERARCHY = {_HAS: (_GENRE, _NETWORK), _AFF: (_GAFF,)}

_ABOX = f"""
@prefix ex: <{_O}> .
ex:h1 a ex:Housemate ; ex:hasGenreInterest ex:a1 .
ex:h2 a ex:Housemate ; ex:hasGenreInterest ex:a2 ; ex:hasNetworkAffinity ex:a3 .
ex:a1 a ex:GenreInterest ; ex:aboutGenre ex:comedy .
ex:a2 a ex:GenreInterest ; ex:aboutGenre ex:drama .
ex:a3 ex:forNetwork ex:abc .
"""

_PARENT_QUERY = f"""PREFIX ex: <{_O}>
SELECT (COUNT(DISTINCT ?h) AS ?n) WHERE {{ ?h a ex:Housemate ; ex:hasInterest ?a . ?a ex:aboutGenre ex:comedy . }}"""
_CHILD_QUERY = f"""PREFIX ex: <{_O}>
SELECT (COUNT(DISTINCT ?h) AS ?n) WHERE {{
  ?h a ex:Housemate ; ex:hasGenreInterest ?a . ?a ex:aboutGenre ex:comedy . }}"""


def _graph() -> Graph:
    g = Graph()
    g.parse(data=_ABOX, format="turtle")
    return g


def _ask_on(graph: Graph):
    async def ask(kind: str, iri: str) -> bool:
        pattern = f"?s a <{iri}>" if kind == "class" else f"?s <{iri}> ?o"
        return bool(graph.query(f"ASK {{ {pattern} }}").askAnswer)

    return ask


def _count(graph: Graph, sparql: str) -> int:
    return int(next(iter(graph.query(sparql)))[0])


class TestTheBug:
    def test_the_parent_query_answers_zero_on_a_store_that_does_not_infer(self) -> None:
        g = _graph()
        assert _count(g, _PARENT_QUERY) == 0  # the silent wrong answer
        assert _count(g, _CHILD_QUERY) == 1

    async def test_the_parent_is_reported_with_its_stored_children(self) -> None:
        found = await unstored_terms(_PARENT_QUERY, _HIERARCHY, _ask_on(_graph()))
        assert [(u.iri, u.kind, u.stored_children) for u in found] == [(_HAS, "property", (_GENRE, _NETWORK))]
        assert _GENRE in found[0].hint() and "does not infer" in found[0].hint()

    async def test_the_rewritten_query_passes(self) -> None:
        assert await unstored_terms(_CHILD_QUERY, _HIERARCHY, _ask_on(_graph())) == []


class TestUnstoredTerms:
    async def test_a_parent_the_data_holds_is_not_reported(self) -> None:
        g = _graph()
        g.parse(data=f"@prefix ex: <{_O}> . ex:h1 ex:hasInterest ex:a1 .", format="turtle")
        assert await unstored_terms(_PARENT_QUERY, _HIERARCHY, _ask_on(g)) == []

    async def test_a_parent_whose_children_hold_no_data_either_is_not_reported(self) -> None:
        # Nothing to rewrite to: 0 may be the true answer.
        assert await unstored_terms(_PARENT_QUERY, _HIERARCHY, _ask_on(Graph())) == []

    async def test_an_unstored_superclass_is_reported(self) -> None:
        sparql = f"PREFIX ex: <{_O}> SELECT (COUNT(DISTINCT ?a) AS ?n) WHERE {{ ?a a ex:Affinity }}"
        found = await unstored_terms(sparql, _HIERARCHY, _ask_on(_graph()))
        assert [(u.iri, u.kind, u.stored_children) for u in found] == [(_AFF, "class", (_GAFF,))]

    async def test_a_parent_inside_a_property_path_is_found(self) -> None:
        sparql = f"PREFIX ex: <{_O}> SELECT ?g WHERE {{ ?h ex:hasInterest/ex:aboutGenre ?g }}"
        found = await unstored_terms(sparql, _HIERARCHY, _ask_on(_graph()))
        assert [u.iri for u in found] == [_HAS]

    async def test_a_schema_predicate_is_reported(self) -> None:
        sparql = (
            f"PREFIX ex: <{_O}> PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#> "
            f"SELECT ?p WHERE {{ ?p rdfs:subPropertyOf* ex:hasInterest . ?h ?p ?a }}"
        )
        found = await unstored_terms(sparql, _HIERARCHY, _ask_on(_graph()))
        assert [u.kind for u in found] == ["schema"]

    @pytest.mark.parametrize("present", [True, None])
    async def test_schema_predicates_are_not_reported_when_stored_or_unknown(self, present) -> None:
        iri = "http://www.w3.org/2000/01/rdf-schema#subClassOf"
        ask = AsyncMock(return_value=present)
        assert await unstored_terms(f"SELECT ?s WHERE {{ ?s <{iri}> ?o }}", {}, ask) == []
        ask.assert_awaited_once_with("property", iri)

    async def test_a_stored_schema_predicate_executes_without_a_rewrite(self) -> None:
        iri = "http://www.w3.org/2000/01/rdf-schema#subClassOf"
        sparql = f"SELECT ?s WHERE {{ ?s <{iri}> ?o }}"
        strategy, translator, client = _strategy([_translation(sparql)], {iri: True})
        result, _ = await _resolve(strategy)
        assert result is not None
        assert translator.translate.await_count == 1
        client.query.assert_awaited_once()

    async def test_rdfs_label_is_not_a_schema_predicate(self) -> None:
        sparql = "SELECT ?l WHERE { ?s <http://www.w3.org/2000/01/rdf-schema#label> ?l }"
        assert await unstored_terms(sparql, _HIERARCHY, _ask_on(_graph())) == []

    async def test_an_unknown_answer_reports_nothing(self) -> None:
        async def unknown(kind: str, iri: str) -> None:
            return None

        assert await unstored_terms(_PARENT_QUERY, _HIERARCHY, unknown) == []

    def test_an_unparseable_query_names_no_terms(self) -> None:
        assert query_terms("SELECT nonsense {") == (frozenset(), frozenset())

    def test_descendants_are_transitive_and_cycle_safe(self) -> None:
        hierarchy = {"a": ("b",), "b": ("c", "a"), "c": ("b",)}
        assert descendants("a", hierarchy) == ("b", "c")


def _strategy(translations: list[TranslationResult], present: dict[str, bool]):
    async def ask(sparql: str) -> bool:
        return next((v for iri, v in present.items() if f"<{iri}>" in sparql), True)

    client = create_autospec(NeptuneGraphClient, instance=True)
    client.query.return_value = [{"n": "1"}]
    client.ask.side_effect = ask
    return stored_term_strategy(
        graph_source(namespace="ns-id", dataNamedGraph="http://example.org/data"), translations, client
    )


def _translation(sparql: str) -> TranslationResult:
    tbox = TBoxContext(classes=[{"uri": _O + "Housemate"}], properties=[], hierarchy=dict(_HIERARCHY))
    return TranslationResult(sparql=sparql, confidence=0.9, valid=True, tbox_context=tbox, trace_steps=[])


async def _resolve(strategy: SparqlStrategy) -> tuple:
    trace = TraceCollector()
    ctx = StrategyContext(embedding=None, options={}, trace=trace, deadline=None, profile={})
    return await strategy.resolve("housemates with a comedy affinity", "ns", ctx), trace


class TestStrategy:
    async def test_a_parent_query_is_rewritten_with_the_stored_children(self) -> None:
        strategy, translator, client = _strategy(
            [_translation(_PARENT_QUERY), _translation(_CHILD_QUERY)], {_HAS: False, _GENRE: True, _NETWORK: True}
        )
        result, trace = await _resolve(strategy)
        assert result is not None
        assert translator.translate.await_count == 2
        hint = translator.translate.await_args_list[1].kwargs["vkg_error_hint"]
        assert _GENRE in hint and _NETWORK in hint
        executed = client.query.await_args.args[0]
        assert "hasGenreInterest" in executed and "hasInterest>" not in executed
        retry = [s for s in trace.steps if s.status == "retry"]
        assert retry and retry[0].detail["terms"] == [_HAS]

    async def test_a_rewrite_that_still_uses_the_parent_declines_instead_of_answering_zero(self) -> None:
        strategy, translator, client = _strategy(
            [_translation(_PARENT_QUERY), _translation(_PARENT_QUERY)], {_HAS: False, _GENRE: True}
        )
        result, trace = await _resolve(strategy)
        assert result is None
        client.query.assert_not_awaited()
        failed = [s for s in trace.steps if s.step == "t2.sparql.failed"]
        assert failed and failed[0].detail["reason"] == "sparql_unstored_term"

    async def test_an_invalid_or_empty_rewrite_declines_without_running_anything(self) -> None:
        invalid = TranslationResult(sparql="", confidence=0.0, valid=False, tbox_context=None, trace_steps=[])
        strategy, translator, client = _strategy([_translation(_PARENT_QUERY), invalid], {_HAS: False, _GENRE: True})
        result, trace = await _resolve(strategy)
        assert result is None
        assert translator.translate.await_count == 2
        client.query.assert_not_awaited()
        failed = [s for s in trace.steps if s.step == "t2.sparql.failed"]
        assert failed and failed[0].detail["reason"] == "sparql_unstored_term"

    async def test_a_check_that_fails_runs_the_query_as_written_and_says_so(self, monkeypatch) -> None:
        strategy, translator, client = _strategy([_translation(_PARENT_QUERY)], {})
        monkeypatch.setattr(strategy_module, "unstored_terms", AsyncMock(side_effect=TypeError("bug")))
        with capture_logs() as logs:
            result, trace = await _resolve(strategy)
        assert result is not None  # fail open
        client.query.assert_awaited_once()
        (entry,) = [e for e in logs if e["event"] == "sparql_stored_term_check_failed"]
        assert (entry["namespace"], entry["data_source_id"], entry["error"]) == ("ns", "src-g1", "TypeError")
        assert entry["raised_at"] and "bug" not in str(entry)
        skipped = [s for s in trace.steps if s.step == "t2.sparql.validate" and s.status == "skipped"]
        assert skipped and skipped[0].detail["reason"] == "sparql_stored_term_check_failed"

    async def test_a_query_on_stored_terms_runs_without_a_rewrite(self) -> None:
        strategy, translator, client = _strategy([_translation(_CHILD_QUERY)], {_HAS: False, _GENRE: True})
        result, _ = await _resolve(strategy)
        assert result is not None
        assert translator.translate.await_count == 1
        client.query.assert_awaited_once()

    async def test_a_query_naming_no_parent_term_asks_nothing(self) -> None:
        strategy, _, client = _strategy([_translation(_CHILD_QUERY)] * 2, {_HAS: False, _GENRE: True})
        await _resolve(strategy)
        await _resolve(strategy)
        assert client.ask.await_count == 0  # no term of the child query has declared children

    async def test_presence_answers_are_cached_per_source(self) -> None:
        strategy, _, client = _strategy(
            [_translation(_PARENT_QUERY), _translation(_CHILD_QUERY)] * 2, {_HAS: False, _GENRE: True}
        )
        await _resolve(strategy)
        first = client.ask.await_count
        await _resolve(strategy)
        assert first == 3 and client.ask.await_count == first  # hasInterest + both children, asked once

    async def test_a_changed_named_graph_does_not_reuse_old_presence_answers(self) -> None:
        present = {_HAS: False, _GENRE: True, _NETWORK: True}
        strategy, translator, client = _strategy([_translation(_PARENT_QUERY), _translation(_CHILD_QUERY)] * 2, present)
        assert (await _resolve(strategy))[0] is not None
        before = client.ask.await_count
        source = dict(strategy._sources.find_sole_graph_source.return_value)
        configuration = json.loads(source["configuration"])
        configuration["dataNamedGraph"] = "http://example.org/second"
        source["configuration"] = json.dumps(configuration)
        strategy._sources.find_sole_graph_source.return_value = source
        present[_HAS] = True
        assert (await _resolve(strategy))[0] is not None
        assert client.ask.await_count > before
        assert translator.translate.await_count == 3
        queries = [call.args[0] for call in client.ask.await_args_list[before:]]
        assert all("FROM <http://example.org/second>" in query for query in queries)
        assert any(f"<{_HAS}>" in query for query in queries)


class TestHierarchyFetch:
    async def test_edges_are_grouped_by_parent_and_unsafe_iris_dropped(self) -> None:
        graph = MagicMock()
        graph.query = AsyncMock(
            return_value=[
                {"child": _GENRE, "parent": _HAS},
                {"child": _NETWORK, "parent": _HAS},
                {"child": _GAFF, "parent": _AFF},
                {"child": "http://x/o#bad>", "parent": _HAS},
            ]
        )
        builder = TBoxContextBuilder(graph, "https://ontology-workbench.local/{namespace}")
        assert await builder._fetch_hierarchy("ns", graph_iris=["https://ontology-workbench.local/ns/g"]) == _HIERARCHY
        sparql = graph.query.await_args.args[0]
        assert "rdfs:subPropertyOf" in sparql and "rdfs:subClassOf" in sparql and "GRAPH <" in sparql
        assert "ORDER BY ?parent ?child" in sparql

    async def test_a_full_hierarchy_page_logs_truncation(self, monkeypatch) -> None:
        from coa_serve.tier2.ontop import tbox_context

        monkeypatch.setattr(tbox_context, "_HIERARCHY_LIMIT", 2)
        graph = MagicMock(query=AsyncMock(return_value=[{"parent": _HAS, "child": _GENRE}] * 2))
        builder = TBoxContextBuilder(graph, "https://ontology-workbench.local/{namespace}")
        with capture_logs() as logs:
            assert await builder._fetch_hierarchy("ns") == {_HAS: (_GENRE,)}
        assert any(
            log["event"] == "tbox_hierarchy_truncated" and log["namespace"] == "ns" and log["limit"] == 2
            for log in logs
        )

    async def test_a_failed_read_yields_no_hierarchy(self) -> None:
        graph = MagicMock()
        graph.query = AsyncMock(side_effect=RuntimeError("neptune down"))
        builder = TBoxContextBuilder(graph, "https://ontology-workbench.local/{namespace}")
        with capture_logs() as logs:
            assert await builder._fetch_hierarchy("ns") == {}
        assert logs[0]["detail"] == "neptune down"


class TestPrompt:
    def test_the_hierarchy_is_rendered_with_the_no_inference_rule(self) -> None:
        builder = TBoxContextBuilder(MagicMock(), "https://ontology-workbench.local/{namespace}")
        ctx = TBoxContext(
            classes=[{"uri": _O + "Housemate", "label": "housemate"}],
            properties=[],
            # Only children already in this context are named: a gated, unmapped or denied term never reaches the
            # prompt through the hierarchy.
            object_properties=[{"uri": uri, "domain": "", "range_class": _AFF} for uri in (_HAS, _GENRE, _NETWORK)],
            hierarchy=dict(_HIERARCHY),
        )
        out = builder.format_for_prompt(ctx, "ns")
        assert "does NOT infer" in out
        line = next(row for row in out.splitlines() if "has children" in row and "hasInterest" in row)
        assert "hasGenreInterest" in line and "hasNetworkAffinity" in line

    def test_no_hierarchy_section_without_declared_children(self) -> None:
        builder = TBoxContextBuilder(MagicMock(), "https://ontology-workbench.local/{namespace}")
        ctx = TBoxContext(classes=[{"uri": _O + "Housemate", "label": "housemate"}], properties=[])
        assert "Hierarchy" not in builder.format_for_prompt(ctx, "ns")
