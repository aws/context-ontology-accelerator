# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ontop: a name compared with a label is looked up on the mapped tables, and the rewrite names the stored label."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.ontop.strategy import OntopStrategy
from coa_serve.tier2.ontop.tbox_context import TBoxContext
from coa_serve.tier2.ontop.vkg_translator import Tier2Result
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector
from rdflib import Graph

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _catalogs_opted_in(monkeypatch):
    """These tests exercise the catalogs, which a request opts into (see ``name_catalog``)."""
    monkeypatch.setenv("SERVE_NAME_CATALOG_DEFAULT", "true")


_EX = "http://example.org/ontology#"
_BRAND, _LABEL = _EX + "Brand", _EX + "brandName"
_DATA = f"""
<http://example.org/b/1> a <{_BRAND}> ; <{_LABEL}> "Coca-Cola" .
<http://example.org/b/2> a <{_BRAND}> ; <{_LABEL}> "Pepsi" .
<http://example.org/b/3> a <{_BRAND}> ; <{_LABEL}> "Zesta" .
"""
_GUESS = f'SELECT ?b WHERE {{ ?b a <{_BRAND}> ; <{_LABEL}> ?l . FILTER(LCASE(STR(?l)) = "cocacola") }}'
_FIXED = f'SELECT ?b WHERE {{ ?b a <{_BRAND}> ; <{_LABEL}> ?l . FILTER(STR(?l) = "Coca-Cola") }}'


def _tbox() -> TBoxContext:
    return TBoxContext(
        classes=[{"uri": _BRAND, "label": "Brand"}],
        properties=[
            {"uri": _LABEL, "label": "brand name", "domain": _BRAND, "range": "http://www.w3.org/2001/XMLSchema#string"}
        ],
    )


def _translation(sparql: str) -> MagicMock:
    result = MagicMock(valid=True, sparql=sparql, confidence=0.8, trace_steps=[], tbox_context=_tbox())
    return result


class _FakeVkg:
    """Ontop stand-in: runs the SPARQL on a small graph and returns rows keyed by the variable names."""

    def __init__(self) -> None:
        self.graph = Graph()
        self.graph.parse(data=_DATA, format="turtle")
        self.queries: list[str] = []

    def known_skew(self, namespace: str) -> None:
        return None  # synchronous; no version skew is kept

    async def resolve(self, *, sparql: str, **_: object) -> Tier2Result:
        self.queries.append(sparql)
        result = self.graph.query(sparql)
        rows = [{str(k): str(v) for k, v in r.asdict().items()} for r in result]
        columns = [str(v) for v in result.vars or []]
        return Tier2Result(query_result=QueryResult(rows=rows, columns=columns, row_count=len(rows), truncated=False))


def _strategy(*translations: str) -> tuple[OntopStrategy, MagicMock, _FakeVkg]:
    translator = MagicMock(translate=AsyncMock(side_effect=[_translation(t) for t in translations]))
    vkg = _FakeVkg()
    return OntopStrategy(nl_to_sparql=translator, vkg_translator=vkg), translator, vkg


def _context() -> StrategyContext:
    return StrategyContext(embedding=None, profile={"groups": ["analyst"]}, options={}, trace=TraceCollector())


class TestOntopStoredNames:
    async def test_a_name_stored_otherwise_is_rewritten_to_the_stored_label(self) -> None:
        strategy, translator, vkg = _strategy(_GUESS, _FIXED)
        result = await strategy.resolve("brands like cocacola", "ns", _context())
        assert translator.translate.await_count == 2
        hint = translator.translate.await_args_list[1].kwargs["vkg_error_hint"]
        assert 'FILTER(STR(?l) = "Coca-Cola")' in hint and "<http" not in hint
        assert result is not None and [r["b"] for r in result.rows] == ["http://example.org/b/1"]

    async def test_a_name_stored_as_written_runs_once(self) -> None:
        exact = f'SELECT ?b WHERE {{ ?b a <{_BRAND}> ; <{_LABEL}> ?l . FILTER(STR(?l) = "Pepsi") }}'
        strategy, translator, _ = _strategy(exact)
        await strategy.resolve("pepsi brands", "ns", _context())
        assert translator.translate.await_count == 1

    async def test_the_catalog_is_read_once_per_caller_profile(self) -> None:
        strategy, _, vkg = _strategy(_GUESS, _FIXED, _GUESS, _FIXED)
        await strategy.resolve("q", "ns", _context())
        await strategy.resolve("q", "ns", _context())
        assert len([q for q in vkg.queries if q.startswith("SELECT DISTINCT ?l WHERE { ?s")]) == 1
        other = StrategyContext(embedding=None, profile={"groups": ["other"]}, options={}, trace=TraceCollector())
        strategy._nl_to_sparql.translate.side_effect = [_translation(_GUESS), _translation(_FIXED)]
        await strategy.resolve("q", "ns", other)
        assert len([q for q in vkg.queries if q.startswith("SELECT DISTINCT ?l WHERE { ?s")]) == 2

    async def test_a_lookup_the_vkg_refuses_runs_the_query_as_written(self) -> None:
        strategy, translator, vkg = _strategy(_GUESS)
        original = vkg.resolve

        async def refusing(*, sparql: str, **kw: object) -> Tier2Result:
            if "DISTINCT ?l" in sparql:
                return Tier2Result(query_result=None, error="firewall_error")
            return await original(sparql=sparql, **kw)

        vkg.resolve = refusing
        await strategy.resolve("q", "ns", _context())
        assert translator.translate.await_count == 1


class TestOntopReview:
    async def test_a_term_equality_on_a_column_label_is_rewritten_to_its_lexical_form(self) -> None:
        plain = f'SELECT ?b WHERE {{ ?b a <{_BRAND}> ; <{_LABEL}> ?l . FILTER(?l = "Coca-Cola") }}'
        strategy, translator, _ = _strategy(plain, _FIXED)
        await strategy.resolve("q", "ns", _context())
        assert translator.translate.await_count == 2  # the tag or type of a mapped column is unknown: STR()

    async def test_a_rewrite_ontop_cannot_run_falls_back_to_the_first_query(self) -> None:
        strategy, _, vkg = _strategy(_GUESS, _FIXED, _FIXED)
        original = vkg.resolve

        async def failing(*, sparql: str, **kw: object) -> Tier2Result:
            if sparql == _FIXED:
                return Tier2Result(query_result=None, error="vkg_translation_error")
            return await original(sparql=sparql, **kw)

        vkg.resolve = failing
        await strategy.resolve("q", "ns", _context())
        assert _GUESS in vkg.queries

    async def test_rows_without_the_label_column_are_dropped(self) -> None:
        from coa_serve.tier2.sparql.name_lookup import _labelled

        assert _labelled([{"v0": "Coca-Cola", "v0_lang": "en"}, {"l": ""}, {"l": "Pepsi"}], _LABEL) == [
            {"s": "", "label": "Pepsi", "lang": "", "p": _LABEL, "by": "label"}
        ]


class TestOntopFindings:
    async def test_the_answer_carries_whether_each_name_is_stored(self) -> None:
        missing = f'SELECT (COUNT(?b) AS ?n) WHERE {{ ?b a <{_BRAND}> ; <{_LABEL}> ?l . FILTER(STR(?l) = "Fanta") }}'
        strategy, _, _ = _strategy(missing)
        result = await strategy.resolve("q", "ns", _context())
        assert result is not None and result.empty_answer
        assert result.name_findings == [
            {
                "name": "Fanta",
                "found": False,
                "matched": False,
                "stored": [],
                "property": _LABEL,
                "iris": [],
                "status": "absent",
            }
        ]

    async def test_a_rewritten_name_is_reported_as_found(self) -> None:
        strategy, _, _ = _strategy(_GUESS, _FIXED)
        result = await strategy.resolve("q", "ns", _context())
        assert result is not None and [f["found"] for f in result.name_findings] == [True]


class TestOntopFindingsScope:
    @pytest.mark.parametrize(
        "test", ['FILTER(STR(?l) != "Fanta")', 'FILTER(CONTAINS(STR(?l), "Fan"))', 'FILTER(STR(?l) NOT IN ("Fanta"))']
    )
    async def test_negated_and_partial_tests_are_not_reported(self, test) -> None:
        query = f"SELECT (COUNT(?b) AS ?n) WHERE {{ ?b a <{_BRAND}> ; <{_LABEL}> ?l . {test} }}"
        strategy, _, _ = _strategy(query, query)
        result = await strategy.resolve("q", "ns", _context())
        assert result is not None and result.name_findings == []


_ZESTO = f'SELECT (COUNT(?b) AS ?n) WHERE {{ ?b a <{_BRAND}> ; <{_LABEL}> ?l . FILTER(STR(?l) = "Zesto") }}'


class TestOntopCertainty:
    """What the answer carries about the names of the executed query (see name_lookup.NameChecks)."""

    async def test_a_name_with_no_finding_is_counted_as_unchecked(self) -> None:
        query = (
            f'SELECT (COUNT(?b) AS ?n) WHERE {{ ?b a <{_BRAND}> ; <{_LABEL}> ?l . FILTER(CONTAINS(STR(?l), "Fan")) }}'
        )
        strategy, _, _ = _strategy(query, query)
        result = await strategy.resolve("q", "ns", _context())
        assert result is not None and result.name_findings == [] and result.names_unchecked == 1

    async def test_a_rewrite_that_found_nothing_has_its_own_names_looked_up(self) -> None:
        strategy, _, _ = _strategy(_GUESS, _ZESTO)
        result = await strategy.resolve("q", "ns", _context())
        assert result is not None and result.empty_answer
        by_name = {f["name"]: f for f in result.name_findings}
        assert by_name["Zesto"]["found"] is False and by_name["Zesto"]["stored"] == ["Zesta"]
        assert [f["matched"] for n, f in by_name.items() if n != "Zesto"] == [True]  # what the rewrite replaced

    async def test_a_check_that_times_out_leaves_no_stale_matched_claim(self, monkeypatch) -> None:
        from coa_serve.deadline import Deadline
        from coa_serve.tier2.sparql.name_lookup import NameLookup

        async def out_of_time(self, *a, **k):
            raise TimeoutError  # what the bounded check turns into "ran out of time", with no clock involved

        monkeypatch.setattr(NameLookup, "checked", out_of_time)
        strategy, _, _ = _strategy(_GUESS, _ZESTO)
        context = _context()
        context.deadline = Deadline.from_budget(60.0)
        result = await strategy.resolve("q", "ns", context)
        assert result is not None and result.name_findings == [] and result.names_unchecked >= 1
