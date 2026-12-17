# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every label test a Tier 2 graph query makes is in the trace with what its exact lookup found, whatever the catalog.

The case: the generated query tests ``?g ex:genreLabel "Sci Fi Fans Club"`` while the graph stores the genre as
"Science Fiction". With the catalog off, the exact lookup finds nothing and nothing else is searched: the query runs
as written, and the trace (and the answer's ``metadata.names``) say the name is not stored exactly as written, never
that it is absent.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.base import QueryResult
from coa_serve.deadline import Deadline
from coa_serve.response_assembler import ResponseAssembler
from coa_serve.tier2.ontop.strategy import OntopStrategy
from coa_serve.tier2.ontop.tbox_context import TBoxContext
from coa_serve.tier2.ontop.vkg_translator import Tier2Result
from coa_serve.tier2.sparql.name_lookup import NameLookup, NameTrace, bounded_check
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector
from rdflib import Graph

from .test_sparql_stored_labels import _D, _EX, _X, _Harness


@pytest.fixture(autouse=True)
def _runner_safe_lookup_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    """rdflib evaluates the lookups in memory, which a loaded CI runner can make slower than production's budgets.

    A test that exercises a timeout raises it directly or sets its own budget.
    """
    monkeypatch.setenv("SERVE_SPARQL_LABEL_EXACT_TIMEOUT_S", "60")
    monkeypatch.setenv("SERVE_SPARQL_ELSEWHERE_TIMEOUT_S", "60")


pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("on_demand_checks")]

_GENRE_LABEL = _EX + "genreLabel"
_GENRES = f"""
@prefix ex: <{_EX}> . @prefix d: <{_D}> .
d:scifi a ex:Genre ; ex:genreLabel "Science Fiction" .
d:doc a ex:Genre ; ex:genreLabel "Documentary (DOC)" .
d:s1 ex:inGenre d:scifi .
"""


def _count(test: str) -> str:
    """A count of the shows of the genres a label test picks."""
    return _X + f"SELECT (COUNT(?s) AS ?n) WHERE {{ ?s ex:inGenre ?g . ?g a ex:Genre ; ex:genreLabel ?l . {test} }}"


_SCI_FI = _X + 'SELECT (COUNT(?s) AS ?n) WHERE { ?s ex:inGenre ?g . ?g a ex:Genre ; ex:genreLabel "Sci Fi Fans Club" }'
_EXACT = _X + 'SELECT (COUNT(?s) AS ?n) WHERE { ?s ex:inGenre ?g . ?g a ex:Genre ; ex:genreLabel "Science Fiction" }'
_ABBREVIATION = _X + 'SELECT ?g WHERE { ?g a ex:Genre ; ex:genreLabel "DOC" }'


def _harness(*queries: str) -> _Harness:
    h = _Harness(*queries)
    h.graph.parse(data=_GENRES, format="turtle")
    return h


async def _resolve(h: _Harness, *, debug: bool = False, **options: object):
    h.trace = TraceCollector()
    ctx = StrategyContext(
        embedding=None, options=dict(options), trace=h.trace, deadline=None, profile={}, schema_visible=debug
    )
    return await h.strategy.resolve("how many science fiction shows", "ns", ctx)


def _name_steps(trace: TraceCollector) -> list[dict]:
    return [
        s.detail for s in trace.steps if isinstance(s.detail, dict) and s.detail.get("reason") == "sparql_name_check"
    ]


def _sent(h: _Harness) -> list[str]:
    return [c.args[0] for c in h.client.query.await_args_list]


class TestSparqlCatalogOff:
    async def test_an_exact_miss_is_in_the_trace_and_the_metadata(self) -> None:
        h = _harness(_SCI_FI)
        result = await _resolve(h, debug=True)
        assert result is not None and result.empty_answer
        assert h.translator.translate.await_count == 1  # the query runs as written: no rewrite
        assert not [q for q in _sent(h) if "?tier" in q or "DISTINCT ?l" in q]  # no catalog read
        (step,) = _name_steps(h.trace)
        assert step["strategy"] == "nl_to_sparql" and step["query"] == "generated"
        (name,) = step["names"]
        assert (
            name["name"] == "Sci Fi Fans Club" and name["property"] == _GENRE_LABEL and name["class"] == _EX + "Genre"
        )
        assert (name["exact"], name["catalog"], name["status"]) == ("not_found", "off", "unknown")
        assert name["finding"] == "source_match_not_found" and name["cached"] is False and "candidates" not in name
        (finding,) = result.name_findings
        assert finding["status"] == "source_match_not_found" and finding["found"] is False
        assert finding["catalogSearched"] is False and finding["otherHoldersCutShort"] is False
        assert result.names_unchecked == 1  # never "certainly empty because of its names"

    async def test_without_debug_detail_the_trace_names_no_schema_term(self) -> None:
        h = _harness(_SCI_FI)
        await _resolve(h)
        (name,) = _name_steps(h.trace)[0]["names"]
        assert "property" not in name and "class" not in name
        assert (name["name"], name["exact"], name["catalog"], name["finding"]) == (
            "Sci Fi Fans Club", "not_found", "off", "source_match_not_found",
        )  # fmt: skip

    async def test_a_case_variant_is_not_traced_as_stored_as_written(self) -> None:
        lower = _X + 'SELECT ?g WHERE { ?g a ex:Genre ; ex:genreLabel "science fiction" }'
        h = _harness(lower, lower)
        await _resolve(h)
        (name,) = _name_steps(h.trace)[0]["names"]
        assert (name["exact"], name["stored"], name["status"]) == (
            "found_case_variant",
            ["Science Fiction"],
            "mismatch",
        )

    async def test_an_exact_hit_is_traced_as_found(self) -> None:
        h = _harness(_EXACT)
        result = await _resolve(h)
        (name,) = _name_steps(h.trace)[0]["names"]
        assert (name["exact"], name["catalog"], name["status"], name["finding"]) == ("found", "off", "fine", "reported")
        assert result.name_findings[0]["status"] == "matched"

    async def test_a_cache_hit_is_still_traced(self) -> None:
        h = _harness(_SCI_FI, _SCI_FI)
        await _resolve(h)
        lookups = len(_sent(h))
        await _resolve(h)
        (name,) = _name_steps(h.trace)[0]["names"]
        assert name["cached"] is True and (name["exact"], name["status"]) == ("not_found", "unknown")
        assert len(_sent(h)) == lookups + 1  # only the answer query ran: no lookup on the second question

    async def test_a_lookup_that_times_out_shows_the_reason(self, monkeypatch) -> None:
        h = _harness(_SCI_FI)
        answer = h.client.query.side_effect

        async def slow_lookup(sparql, **kwargs):
            if "AS ?label" in sparql:
                raise TimeoutError
            return await answer(sparql, **kwargs)

        h.client.query.side_effect = slow_lookup
        result = await _resolve(h)
        assert result is not None and h.translator.translate.await_count == 1
        (name,) = _name_steps(h.trace)[0]["names"]
        assert (name["exact"], name["exactReason"], name["status"]) == ("failed", "timeout", "unchecked")
        assert result.name_findings == [] and result.names_unchecked == 1

    async def test_a_lookup_that_failed_a_moment_ago_is_traced_as_skipped(self) -> None:
        h = _harness(_SCI_FI, _SCI_FI)
        answer = h.client.query.side_effect

        async def failing(sparql, **kwargs):
            if "AS ?label" in sparql:
                raise ConnectionError
            return await answer(sparql, **kwargs)

        h.client.query.side_effect = failing
        await _resolve(h)
        assert _name_steps(h.trace)[0]["names"][0]["exactReason"] == "ConnectionError"
        await _resolve(h)
        (name,) = _name_steps(h.trace)[0]["names"]
        assert (name["exact"], name["exactReason"]) == ("skipped", "failed_recently")

    @pytest.mark.parametrize(
        ("test", "because"),
        [('FILTER(CONTAINS(STR(?l), "Fiction"))', "partial"), ('FILTER(STR(?l) != "Sci Fi Fans Club")', "negated")],
    )
    async def test_a_partial_or_negated_test_says_why_the_answer_does_not_name_it(self, test, because) -> None:
        h = _harness(_count(test))
        result = await _resolve(h)
        (name,) = _name_steps(h.trace)[0]["names"]
        assert name["exact"] in ("found", "not_found")  # looked up exactly, as before
        assert name["finding"] == "none" and name["noFindingBecause"] == because
        assert result.name_findings == []

    async def test_a_pattern_is_not_looked_up(self) -> None:
        pattern = _count('FILTER(REGEX(STR(?l), "sci.?fi", "i"))')
        h = _harness(pattern, pattern)
        await _resolve(h)
        name = _name_steps(h.trace)[0]["names"][0]
        assert (name["exact"], name["exactReason"], name["noFindingBecause"]) == ("skipped", "pattern", "pattern")

    async def test_names_past_the_lookup_cap_are_counted(self) -> None:
        names = ", ".join(f'"Genre {i}"' for i in range(8))
        h = _harness(_count(f"FILTER(STR(?l) IN ({names}))"))
        await _resolve(h)
        (step,) = _name_steps(h.trace)
        assert len(step["names"]) == 5 and step["notLookedUp"] == 3

    async def test_a_rewrite_whose_names_were_traced_is_traced_once(self) -> None:
        pattern = _count('FILTER(REGEX(STR(?l), "sci.?fi", "i"))')
        h = _harness(pattern, _SCI_FI)
        result = await _resolve(h)
        assert result is not None and result.empty_answer
        assert [s["query"] for s in _name_steps(h.trace)] == ["generated", "rewrite"]


class TestSparqlCatalogOn:
    async def test_the_catalog_candidates_are_listed(self) -> None:
        h = _harness(_ABBREVIATION, _ABBREVIATION)
        await _resolve(h, nameCatalog=True, debug=True)
        (name,) = _name_steps(h.trace)[0]["names"]
        assert (name["exact"], name["catalog"], name["status"]) == ("not_found", "found", "mismatch")
        assert [(c["label"], c["iri"]) for c in name["candidates"]] == [("Documentary (DOC)", _D + "doc")]
        assert name["candidates"][0]["tier"] == 1

    async def test_without_debug_detail_the_candidates_are_labels_and_tiers_only(self) -> None:
        h = _harness(_ABBREVIATION, _ABBREVIATION)
        await _resolve(h, nameCatalog=True)
        (name,) = _name_steps(h.trace)[0]["names"]
        assert name["candidates"] == [{"label": "Documentary (DOC)", "tier": 1}]

    async def test_a_catalog_with_nothing_for_the_name_is_said_so(self) -> None:
        h = _harness(_SCI_FI)
        result = await _resolve(h, nameCatalog=True)
        (name,) = _name_steps(h.trace)[0]["names"]
        assert (name["exact"], name["catalog"], name["status"]) == ("not_found", "nothing", "none")
        assert result.name_findings[0]["status"] == "absent"  # a complete search may say absent


class TestTheWholeCheckCutShort:
    async def test_a_check_out_of_time_leaves_the_names_not_finished(self, monkeypatch) -> None:
        monkeypatch.setenv("SERVE_SPARQL_LABEL_EXACT_TIMEOUT_S", "30")
        graph = Graph().parse(data=_GENRES, format="turtle")

        async def run(text: str):
            await asyncio.sleep(5)
            return [{k: str(v) for k, v in r.asdict().items()} for r in graph.query(text)]

        from .test_sparql_stored_labels import _tbox

        trace = NameTrace()
        check = NameLookup().mislabeled(
            _SCI_FI, _tbox(), frozenset(), ("s", "g"), lambda t: (t, 10_000), run, catalogs=False, trace=trace
        )
        assert await bounded_check(check, Deadline.from_budget(0.2)) == []
        assert trace.detail()["timedOut"] is True and trace.names[0]["exact"] == "not_finished"


# --- Ontop: the same lookups, through the VKG (no IRIs: the stored label is the identifier) ---

_SHOW, _SHOW_GENRE = _EX + "Show", _EX + "genreName"
_ONTOP_DATA = f"""
<http://example.org/s/1> a <{_SHOW}> ; <{_SHOW_GENRE}> "Science Fiction" .
<http://example.org/s/2> a <{_SHOW}> ; <{_SHOW_GENRE}> "Drama" .
"""
_ONTOP_MISS = (
    f'SELECT (COUNT(?s) AS ?n) WHERE {{ ?s a <{_SHOW}> ; <{_SHOW_GENRE}> ?l . FILTER(STR(?l) = "Sci Fi Fans Club") }}'
)


def _ontop_tbox() -> TBoxContext:
    return TBoxContext(
        classes=[{"uri": _SHOW, "label": "Show"}],
        properties=[{"uri": _SHOW_GENRE, "domain": _SHOW, "range": "http://www.w3.org/2001/XMLSchema#string"}],
    )


class _FakeVkg:
    def __init__(self) -> None:
        self.graph = Graph().parse(data=_ONTOP_DATA, format="turtle")
        self.queries: list[str] = []

    def known_skew(self, namespace: str) -> None:
        return None  # synchronous; no version skew is kept

    async def resolve(self, *, sparql: str, **_: object) -> Tier2Result:
        self.queries.append(sparql)
        result = self.graph.query(sparql)
        rows = [{str(k): str(v) for k, v in r.asdict().items()} for r in result]
        columns = [str(v) for v in result.vars or []]
        return Tier2Result(query_result=QueryResult(rows=rows, columns=columns, row_count=len(rows), truncated=False))


def _ontop(*queries: str) -> tuple[OntopStrategy, MagicMock, _FakeVkg]:
    results = [
        MagicMock(valid=True, sparql=q, confidence=0.8, trace_steps=[], tbox_context=_ontop_tbox()) for q in queries
    ]
    translator = MagicMock(translate=AsyncMock(side_effect=results))
    vkg = _FakeVkg()
    return OntopStrategy(nl_to_sparql=translator, vkg_translator=vkg), translator, vkg


class TestOntop:
    async def test_an_exact_miss_is_in_the_trace_and_the_metadata(self) -> None:
        strategy, translator, _ = _ontop(_ONTOP_MISS)
        trace = TraceCollector()
        result = await strategy.resolve("q", "ns", StrategyContext(embedding=None, profile={}, options={}, trace=trace))
        assert result is not None and result.empty_answer and translator.translate.await_count == 1
        (step,) = _name_steps(trace)
        assert step["strategy"] == "ontop"
        (name,) = step["names"]
        assert "property" not in name and "class" not in name  # no debug detail asked for
        assert (name["exact"], name["catalog"], name["status"]) == ("not_found", "off", "unknown")
        assert [f["status"] for f in result.name_findings] == ["source_match_not_found"] and result.names_unchecked == 1

    async def test_with_debug_detail_the_tested_property_is_shown(self) -> None:
        strategy, _, _ = _ontop(_ONTOP_MISS)
        trace = TraceCollector()
        ctx = StrategyContext(embedding=None, profile={}, options={}, trace=trace, schema_visible=True)
        await strategy.resolve("q", "ns", ctx)
        assert _name_steps(trace)[0]["names"][0]["property"] == _SHOW_GENRE


class TestTheAnswerDoesNotOverClaim:
    _INEXACT = {
        "name": "Sci Fi Fans Club",
        "found": False,
        "matched": False,
        "stored": [],
        "property": _GENRE_LABEL,
        "iris": [],
        "status": "source_match_not_found",
        "catalogSearched": False,
        "otherHoldersCutShort": False,
    }

    def _assemble(self, findings, unchecked):
        return ResponseAssembler().assemble_tier2(
            rows=[{"n": "0"}], columns=["n"], sql_used=None, sparql="SELECT ...", confidence=0.9,
            ontology_version=None, data_sources=None, trace=TraceCollector(), namespace="ns",
            name_findings=findings, empty_answer=True, names_unchecked=unchecked,
        )  # fmt: skip

    def test_an_unverified_miss_is_not_called_absent_nor_the_certain_cause(self) -> None:
        result = self._assemble([self._INEXACT], 1)
        text = result.synthesized_answer
        assert "`Sci Fi Fans Club` is not stored exactly as written" in text and "may be why" in text
        assert "No stored name matches" not in text and "not a count of 0" not in text
        assert result.confidence.score == pytest.approx(self._assemble([], 0).confidence.score)

    def test_with_the_catalog_searched_it_never_says_other_spellings_were_not_searched(self) -> None:
        cut_short = {**self._INEXACT, "catalogSearched": True, "otherHoldersCutShort": True}
        text = self._assemble([cut_short], 1).synthesized_answer
        assert "No label equal to `Sci Fi Fans Club` was found on the property the query tests, nor a close" in text
        assert "other entities hold that name, more than could be read" in text
        assert "other spellings" not in text and "not a count of 0" not in text

    def test_without_the_catalog_and_with_holders_cut_short_both_are_said(self) -> None:
        both = {**self._INEXACT, "otherHoldersCutShort": True}
        text = self._assemble([both], 1).synthesized_answer
        assert "other spellings of it were not searched, and other entities hold that name" in text

    def test_even_with_no_unchecked_count_it_is_never_certain(self) -> None:
        assert "not a count of 0" not in self._assemble([self._INEXACT], 0).synthesized_answer

    def test_the_status_is_kept_in_the_metadata_without_debug(self) -> None:
        assert self._assemble([self._INEXACT], 1).metadata["names"][0]["status"] == "source_match_not_found"
