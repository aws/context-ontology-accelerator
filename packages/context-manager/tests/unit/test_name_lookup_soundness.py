# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The name checks never overstate what they found: an empty answer is called certain only when every name it tests
was checked, a name a source cannot confirm is not a mismatch, and the lookups on other classes stay bounded."""

from __future__ import annotations

import pytest
from coa_serve.response_assembler import ResponseAssembler
from coa_serve.tier2.ontop.tbox_context import TBoxContext
from coa_serve.tier2.sparql.label_catalog import similarity
from coa_serve.tier2.sparql.name_lookup import NameLookup
from coa_serve.tier2.sparql.stored_labels import (
    MAX_LOOKUPS,
    MAX_MATCHES,
    LabelMatch,
    LabelUse,
    MislabeledName,
    decide,
    trace_names,
)
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector
from rdflib import Graph

from .test_ontop_stored_names import _BRAND as _OP_BRAND
from .test_ontop_stored_names import _DATA as _OP_DATA
from .test_ontop_stored_names import _LABEL as _OP_LABEL
from .test_ontop_stored_names import _tbox as _op_tbox
from .test_sparql_stored_labels import _EX, _UNUSED, _X, _Harness, _tbox, _with_topic
from .test_sparql_stored_labels import _GUESS as _GUESS_LABEL

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("on_demand_checks")]

_D = "http://example.org/data/"
_RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
_XSD = "http://www.w3.org/2001/XMLSchema#"


@pytest.fixture(autouse=True)
def _catalogs_on(monkeypatch):
    monkeypatch.setenv("SERVE_NAME_CATALOG_DEFAULT", "true")
    # The lookup on other classes has its own 5 s budget; on a loaded CI runner the in-memory store can exceed it,
    # and the step is then skipped, which is not what these tests check. Their budget is the test's, not the step's.
    monkeypatch.setenv("SERVE_SPARQL_ELSEWHERE_TIMEOUT_S", "120")


def _assemble(findings, *, unchecked: int = 0, rows=()):
    return ResponseAssembler().assemble_tier2(
        rows=list(rows), columns=[], sql_used=None, sparql="SELECT ...", confidence=0.9, ontology_version=None,
        data_sources=None, trace=TraceCollector(), namespace="ns", name_findings=findings, empty_answer=True,
        names_unchecked=unchecked,
    )  # fmt: skip


_MISSING = {"name": "Fizzo", "found": False, "matched": False, "stored": [], "property": _EX + "p", "iris": []}


class TestCertainty:
    """The answer says the name is why a query found nothing only when every name the query tests was checked."""

    def test_a_name_not_checked_keeps_the_cause_from_being_asserted(self) -> None:
        answer = _assemble([_MISSING], unchecked=1)
        assert "may be why" in answer.synthesized_answer and "not a count of 0" not in answer.synthesized_answer
        assert answer.confidence.score == pytest.approx(_assemble([], rows=[]).confidence.score)

    def test_every_name_checked_and_none_stored_is_certain(self) -> None:
        assert "not a count of 0" in _assemble([_MISSING], unchecked=0).synthesized_answer

    async def test_a_name_the_lookup_could_not_confirm_is_counted_as_not_checked(self) -> None:
        # "Fizzo" is stored nowhere; the second name is tested by CONTAINS (a partial test is never reported)
        query = _X + (
            'SELECT (COUNT(?g) AS ?n) WHERE { { ?g ex:genreLabel "Fizzo" } UNION '
            '{ ?g ex:genreLabel ?l FILTER(CONTAINS(STR(?l), "zz")) } }'
        )
        h = _Harness(query)
        result = await h.resolve()
        assert result is not None and result.empty_answer
        assert [f["found"] for f in result.name_findings] == [False]
        assert result.names_unchecked == 1
        answer = _assemble(result.name_findings, unchecked=result.names_unchecked)
        assert "may be why" in answer.synthesized_answer

    async def test_a_negated_test_cannot_empty_an_answer_and_is_not_counted(self) -> None:
        query = _X + 'SELECT (COUNT(?g) AS ?n) WHERE { ?g ex:genreLabel ?l FILTER(?l = "Fizzo" && ?l != "Zed") }'
        result = await _Harness(query).resolve()
        assert result is not None and result.names_unchecked == 0


class TestAnExactNameWithoutIris:
    """On a source that returns no IRIs an exact stored name is not a mismatch: it is only not confirmed."""

    _USE = LabelUse(_OP_LABEL, "Zesta", "equals", _OP_BRAND)

    def _rows(self):
        return [{"s": "", "label": "Zesta", "lang": "", "tier": "0", "p": _OP_LABEL, "by": "label"}]

    def test_the_equality_is_not_reported_as_stored_otherwise(self) -> None:
        status, matches, reason = decide(self._USE, self._rows())
        assert reason == "unverified" and status == "mismatch"
        hint = MislabeledName(self._USE, matches, reason).hint()
        assert 'FILTER(STR(?l) = "Zesta")' in hint and "does not match it" not in hint

    def test_an_equality_on_the_lexical_form_is_fine(self) -> None:
        use = LabelUse(_OP_LABEL, "Zesta", "equals", _OP_BRAND, label_chain=("Builtin_STR",))
        assert decide(use, self._rows())[0] == "fine"

    async def test_it_drives_the_rewrite_but_stays_out_of_the_findings(self) -> None:
        graph = Graph().parse(data=_OP_DATA, format="turtle")
        query = f'SELECT ?b WHERE {{ ?b a <{_OP_BRAND}> ; <{_OP_LABEL}> ?l . FILTER(?l = "Zesta") }}'

        async def run(text: str):
            return [{k: str(v) for k, v in r.asdict().items()} for r in graph.query(text)]

        lookup = NameLookup()
        args = (query, _op_tbox(), frozenset(), ("s", "g"), lambda t: (t, 10_000), run)
        (m,) = await lookup.mislabeled(*args, by_label=True)
        assert m.reason == "unverified"
        checked = await lookup.checked(*args, by_label=True)
        assert checked.findings == [] and checked.unchecked == 1


def _topic_tbox(*, programs: bool = False) -> TBoxContext:
    tbox = _with_topic(_tbox())
    if programs:
        tbox.classes = [*tbox.classes, {"uri": _EX + "Program", "label": "Program"}]
        tbox.properties = [
            *tbox.properties,
            {"uri": _EX + "programLabel", "domain": _EX + "Program", "range": _XSD + "string"},
        ]
    return tbox


def _lookup_args(graph: Graph, tbox: TBoxContext, query: str):
    async def run(text: str):
        return [{k: str(v) for k, v in r.asdict().items()} for r in graph.query(_UNUSED.sub("", text))]

    return (_X + query, tbox, frozenset(), ("src", "g"), lambda t: (t, 10_000), run)


_GENRE_GALA = 'SELECT ?g WHERE { ?g a ex:Genre ; ex:genreLabel "Gala" . }'


def _graph_of(turtle: str) -> Graph:
    return Graph().parse(
        data=f"@prefix ex: <{_EX}> . @prefix d: <{_D}> . @prefix rdfs: <{_RDFS_LABEL[:-5]}> . {turtle}"
    )


class TestTheNameOfAnotherClass:
    async def test_a_name_held_under_rdfs_label_is_found(self) -> None:
        graph = _graph_of('d:t1 a ex:Topic ; rdfs:label "Gala" .')
        (m,) = await NameLookup().mislabeled(*_lookup_args(graph, _topic_tbox(), _GENRE_GALA))
        assert m.reason == "other_class" and [(x.iri, x.via) for x in m.matches] == [(_D + "t1", _RDFS_LABEL)]

    async def test_a_name_held_under_skos_preflabel_is_found(self) -> None:
        pref = "http://www.w3.org/2004/02/skos/core#prefLabel"
        graph = _graph_of(f'd:t1 a ex:Topic ; <{pref}> "Gala" .')
        (m,) = await NameLookup().mislabeled(*_lookup_args(graph, _topic_tbox(), _GENRE_GALA))
        assert m.reason == "other_class" and [x.via for x in m.matches] == [pref]

    async def test_holders_that_fill_the_read_ahead_of_the_queryable_one_are_not_taken_for_none(self) -> None:
        # 60 holders of a class the model cannot query, then a Topic: the read stops before the Topic
        misc = "".join(f'd:m{i} a ex:Misc ; ex:topicLabel "Gala" . ' for i in range(60))
        graph = _graph_of(misc + 'd:t1 a ex:Topic ; ex:topicLabel "Gala" .')
        lookup, args = NameLookup(), _lookup_args(graph, _topic_tbox(), _GENRE_GALA)
        await lookup.mislabeled(*args)
        checked = await lookup.checked(*args)
        # not reported as absent: what holds the name was not all read (the catalog was, and found nothing)
        (finding,) = [f.to_dict() for f in checked.findings]
        assert finding["status"] == "source_match_not_found" and finding["found"] is False
        assert finding["catalogSearched"] is True and finding["otherHoldersCutShort"] is True
        assert checked.unchecked == 1
        text = _assemble([finding], unchecked=checked.unchecked).synthesized_answer
        assert "No label equal to `Gala` was found on the property the query tests, nor a close spelling" in text
        assert "other entities hold that name, more than could be read" in text
        assert "other spellings" not in text and "not a count of 0" not in text

    async def test_more_holders_than_are_named_is_ambiguous_not_a_partial_list(self) -> None:
        programs = "".join(f'd:p{i} a ex:Program ; ex:programLabel "Gala" . ' for i in range(MAX_MATCHES + 2))
        graph = _graph_of(programs + 'd:t1 a ex:Topic ; ex:topicLabel "Gala" .')
        tbox = _topic_tbox(programs=True)
        lookup, args = NameLookup(), _lookup_args(graph, tbox, _GENRE_GALA)
        assert await lookup.mislabeled(*args) == []  # no hint names five of the eight and drops the Topic
        checked = await lookup.checked(*args)
        assert checked.findings == [] and checked.unchecked == 1

    async def test_the_holders_within_the_limit_are_all_named(self) -> None:
        programs = "".join(f'd:p{i} a ex:Program ; ex:programLabel "Gala" . ' for i in range(MAX_MATCHES - 1))
        graph = _graph_of(programs + 'd:t1 a ex:Topic ; ex:topicLabel "Gala" .')
        (m,) = await NameLookup().mislabeled(*_lookup_args(graph, _topic_tbox(programs=True), _GENRE_GALA))
        assert m.reason == "other_class" and len(m.matches) == MAX_MATCHES

    async def test_the_properties_are_split_across_queries_by_the_branch_limit(self, monkeypatch) -> None:
        graph = _graph_of('d:t1 a ex:Topic ; ex:topicLabel "Gala" .')
        sent: list[str] = []
        base = _lookup_args(graph, _topic_tbox(), _GENRE_GALA)
        inner = base[-1]

        async def run(text: str):
            sent.append(text)
            return await inner(text)

        def elsewhere_queries() -> list[str]:
            return [q for q in sent if "LIMIT 50" in q]

        await NameLookup().mislabeled(*base[:-1], run)
        (together,) = elsewhere_queries()
        sent.clear()
        monkeypatch.setenv("SERVE_SPARQL_LOOKUP_BRANCHES_MAX", "1")
        await NameLookup().mislabeled(*base[:-1], run)
        split = elsewhere_queries()
        assert len(split) > 1
        # each carries one label property, and together they search every one the single query did
        assert all(q.count(" AS ?p)") == q.count("BIND(<") for q in split)
        assert sorted({p for q in split for p in _bound_props(q)}) == sorted(set(_bound_props(together)))
        assert all(len(set(_bound_props(q))) == 1 for q in split)


class TestTheTestedClassHoldsTheNameElsewhere:
    """The tested class itself holds the name, under a label property the query does not test."""

    _TOPIC_GALA = 'SELECT ?t WHERE { ?t a ex:Topic ; ex:topicLabel "Gala" . }'

    async def test_it_is_found_and_not_matched_never_absent(self) -> None:
        graph = _graph_of('d:t1 a ex:Topic ; rdfs:label "Gala" .')
        lookup, args = NameLookup(), _lookup_args(graph, _topic_tbox(), self._TOPIC_GALA)
        (m,) = await lookup.mislabeled(*args)
        assert m.reason == "stored_otherwise" and [(x.iri, x.via) for x in m.matches] == [(_D + "t1", _RDFS_LABEL)]
        checked = await lookup.checked(*args)
        assert [(f.found, f.matched) for f in checked.findings] == [(True, False)]
        answer = _assemble([f.to_dict() for f in checked.findings], unchecked=checked.unchecked)
        assert "is stored as `Gala`" in answer.synthesized_answer and "No stored name" not in answer.synthesized_answer

    async def test_another_class_holding_it_too_is_not_preferred_over_the_tested_class(self) -> None:
        graph = _graph_of('d:t1 a ex:Topic ; rdfs:label "Gala" . d:g1 a ex:Genre ; ex:genreLabel "Gala" .')
        (m,) = await NameLookup().mislabeled(*_lookup_args(graph, _topic_tbox(), self._TOPIC_GALA))
        assert m.reason == "stored_otherwise" and {x.iri for x in m.matches} == {_D + "t1"}


def _bound_props(query: str) -> list[str]:
    import re

    return re.findall(r"BIND\(<([^>]+)> AS \?p\)", query)


class TestMergedFindings:
    """The executed query's own finding wins over what a rewrite claimed, and a rewritten query is checked again."""

    _KEEP = _X + 'SELECT (COUNT(?g) AS ?n) WHERE { ?g ex:genreLabel "comedy" }'
    _OTHER = _X + 'SELECT (COUNT(?g) AS ?n) WHERE { ?g ex:genreLabel "Comedie" }'

    async def test_a_rewrite_that_keeps_the_name_does_not_claim_it_matched(self) -> None:
        h = _Harness(self._KEEP, self._KEEP)
        result = await h.resolve()
        assert h.translator.translate.await_count == 2 and result.empty_answer
        (finding,) = result.name_findings
        assert (finding["found"], finding["matched"]) == (True, False)
        answer = _assemble(result.name_findings, unchecked=result.names_unchecked)
        assert "is stored as `Comedy`" in answer.synthesized_answer

    async def test_a_rewrite_that_writes_another_wrong_name_is_checked_again(self) -> None:
        h = _Harness(self._KEEP, self._OTHER)
        result = await h.resolve()
        by_name = {f["name"]: f for f in result.name_findings}
        assert by_name["Comedie"]["matched"] is False  # looked up now, not left to the rewrite's claim for "comedy"
        assert "Comedie" in _assemble(result.name_findings, unchecked=result.names_unchecked).synthesized_answer

    async def test_a_check_that_times_out_leaves_no_stale_matched_claim(self, monkeypatch) -> None:
        from coa_serve.deadline import Deadline

        async def out_of_time(self, *a, **k):
            raise TimeoutError  # what the bounded check turns into "ran out of time", with no clock involved

        monkeypatch.setattr(NameLookup, "checked", out_of_time)
        gone = _X + "SELECT (COUNT(?h) AS ?n) WHERE { ?h ex:hasNetworkAffinity ?a . ?a ex:forNetwork <urn:none> }"
        h = _Harness(_GUESS_LABEL, gone)
        ctx = StrategyContext(
            embedding=None, options={}, trace=TraceCollector(), deadline=Deadline.from_budget(60.0), profile={}
        )
        result = await h.strategy.resolve("q", "ns", ctx)
        assert result is not None and result.name_findings == [] and result.names_unchecked >= 1


class TestTheCatalogsKeptAndNamed:
    """Questions and refreshes agree on which catalogs are held (the one asked for most is the last dropped)."""

    async def test_a_catalog_pushed_out_of_the_cache_is_read_again(self, monkeypatch) -> None:
        monkeypatch.setenv("SERVE_NAME_CATALOG_CACHE_MAX", "2")
        tbox = _topic_tbox()
        graph = _graph_of(
            'd:n a ex:Network ; ex:networkLabel "Northwind Broadcasting Company (NWB)" . '
            'd:g a ex:Genre ; ex:genreLabel "Comedy" . d:t a ex:Topic ; ex:topicLabel "Events" .'
        )
        sent: list[str] = []
        inner = _lookup_args(graph, tbox, "")[-1]

        async def run(text: str):
            sent.append(text)
            return await inner(text)

        scope = ("src", "g")
        asked = {
            "network": 'SELECT ?n WHERE { ?n a ex:Network ; ex:networkLabel "NWB" . }',
            "genre": 'SELECT ?g WHERE { ?g a ex:Genre ; ex:genreLabel "Comedie" . }',
            "topic": 'SELECT ?t WHERE { ?t a ex:Topic ; ex:topicLabel "Event" . }',
        }
        lookup = NameLookup(scheduled=True)

        async def question(which: str):
            return await lookup.mislabeled(_X + asked[which], tbox, frozenset(), scope, lambda t: (t, 10_000), run)

        await question("network")
        await question("genre")
        assert await lookup.refresh_catalogs(scope, run, 4) == 2
        await question("network")  # the network catalog is the one asked for lately
        await question("topic")  # a third catalog is named: the one asked for least lately (genres) is dropped
        await lookup.refresh_catalogs(scope, run, 4)
        # the genre catalog was pushed out of the cache: a question names it again and the refresh reads it again
        assert await question("genre") == []
        assert await lookup.refresh_catalogs(scope, run, 4) >= 1
        (m,) = await question("genre")
        assert [x.label for x in m.matches] == ["Comedy"]
        # and the network catalog, asked for in between, is still held
        (n,) = await question("network")
        assert {x.iri for x in n.matches} == {_D + "n"}

    async def test_a_catalog_the_cache_no_longer_holds_is_read_again_before_its_time(self) -> None:
        from coa_serve.clients.ttl_cache import TtlLruCache

        graph = _graph_of('d:n a ex:Network ; ex:networkLabel "Northwind Broadcasting Company (NWB)" .')
        base = _lookup_args(graph, _topic_tbox(), "")
        run, scope = base[-1], ("src", "g")
        lookup = NameLookup(scheduled=True)
        query = _X + 'SELECT ?n WHERE { ?n a ex:Network ; ex:networkLabel "NWB" . }'
        await lookup.mislabeled(query, _topic_tbox(), frozenset(), scope, lambda t: (t, 10_000), run)
        assert await lookup.refresh_catalogs(scope, run, 4) == 1
        assert await lookup.refresh_catalogs(scope, run, 4) == 0  # held, and read lately
        # No public seam shortens the catalog cache's lifetime, so the eviction is the minimal private reset.
        lookup._catalogs = TtlLruCache(ttl_s=3600.0, max_size=4)
        assert await lookup.refresh_catalogs(scope, run, 4) == 1  # not held: read again, not left without suggestions


def _genre_union(names: list[str]) -> str:
    return (
        _X
        + "SELECT (COUNT(?g) AS ?n) WHERE { "
        + " UNION ".join(f'{{ ?g a ex:Genre ; ex:genreLabel "{n}" }}' for n in names)
        + " }"
    )


class TestNamesTheCheckNeverSees:
    """A name the query tests that is not looked up (past the lookup cap, too long, typed) is left unchecked."""

    async def _checked(self, query: str):
        args = _lookup_args(_graph_of(""), _tbox(), "")
        return await NameLookup().checked(query, *args[1:], cached_only=False)

    async def test_names_past_the_lookup_cap_are_counted(self) -> None:
        names = [f"absent{i}" for i in range(MAX_LOOKUPS + 2)]
        checked = await self._checked(_genre_union(names))
        assert len(checked.findings) == MAX_LOOKUPS  # the five looked up are all absent ...
        assert checked.unchecked == 2  # ... and the two the query also tests are not looked up

    async def test_a_list_and_a_values_block_past_the_cap_are_counted(self) -> None:
        listed = ", ".join(f'"n{i}"' for i in range(MAX_LOOKUPS + 3))
        in_list = _X + f"SELECT ?g WHERE {{ ?g ex:genreLabel ?l FILTER(?l IN ({listed})) }}"
        values = _X + "SELECT ?g WHERE { ?g ex:genreLabel ?l VALUES ?l { " + listed.replace(",", "") + " } }"
        assert (await self._checked(in_list)).unchecked == 3
        assert (await self._checked(values)).unchecked == 3

    async def test_a_name_too_long_to_be_a_name_is_unchecked(self) -> None:
        query = _X + f'SELECT ?g WHERE {{ ?g a ex:Genre ; ex:genreLabel "{"x" * 500}" }}'
        assert (await self._checked(query)).unchecked == 1

    async def test_an_equality_on_a_typed_literal_is_unchecked(self) -> None:
        typed = f'"Fizzo"^^<{_XSD}token>'
        triple = _X + f"SELECT ?g WHERE {{ ?g a ex:Genre ; ex:genreLabel {typed} }}"
        compared = _X + f"SELECT ?g WHERE {{ ?g a ex:Genre ; ex:genreLabel ?l FILTER(?l = {typed}) }}"
        assert (await self._checked(triple)).unchecked == 1 and (await self._checked(compared)).unchecked == 1

    async def test_a_regex_pattern_too_long_to_be_a_name_is_unchecked(self) -> None:
        query = _X + (
            f'SELECT ?g WHERE {{ ?g a ex:Genre ; ex:genreLabel "Fizzo" . ?g ex:genreLabel ?l '
            f'FILTER(REGEX(?l, "^{"x" * 300}$")) }}'
        )
        checked = await self._checked(query)
        assert len(checked.findings) == 1 and checked.unchecked == 1  # "Fizzo" is looked up, the pattern is not

    async def test_a_negated_test_that_is_not_looked_up_is_not_counted(self) -> None:
        query = _X + f'SELECT ?g WHERE {{ ?g a ex:Genre ; ex:genreLabel ?l FILTER(?l != "{"x" * 500}") }}'
        assert (await self._checked(query)).unchecked == 0

    async def test_a_name_in_one_place_is_one_name(self) -> None:
        checked = await self._checked(_genre_union(["a", "a", "b"]))
        assert checked.unchecked == 0 and len(checked.findings) == 2


class TestNamesThatCannotBeRead:
    async def test_a_query_whose_names_cannot_be_read_off_is_left_unchecked(self, monkeypatch) -> None:
        from coa_serve.tier2.sparql import name_lookup

        def broken(*_: object) -> list:
            raise ValueError("unforeseen shape")

        monkeypatch.setattr(name_lookup, "label_tests", broken)
        args = _lookup_args(_graph_of(""), _tbox(), _GENRE_GALA)
        checked = await NameLookup().checked(*args)
        assert checked.findings == [] and checked.unchecked == 1


class TestPinnedBehaviour:
    """Behaviour a mutation run showed no test pinned."""

    def _similar_rows(self, use: LabelUse, labels: list[str]):
        return [
            {"s": f"http://example.org/e{i}", "label": label, "lang": "", "tier": "3", "p": use.prop}
            for i, label in enumerate(labels)
        ]

    def test_the_closest_spellings_are_the_ones_kept_most_similar_first(self) -> None:
        use = LabelUse(_EX + "networkLabel", "ACME", "equals")
        labels = ["ACME Extra Plus", "ACME2", "ACMEU", "ACME Deportes", "ACME News", "ACME Classic", "ACME Ocho"]
        _, matches, _ = decide(use, [], self._similar_rows(use, labels))
        scores = [similarity("ACME", m.label) for m in matches]
        assert len(matches) == MAX_MATCHES and scores == sorted(scores, reverse=True)
        dropped = [similarity("ACME", label) for label in labels if label not in {m.label for m in matches}]
        assert max(dropped) <= min(scores)

    def test_a_hidden_label_is_never_in_the_trace(self) -> None:
        use = LabelUse(_EX + "networkLabel", "nwb", "equals")
        shown = LabelMatch("http://x/1", "NWB (TV)", "", 1, _EX + "networkLabel")
        secret = LabelMatch("http://x/2", "secret-name", "", 1, "http://www.w3.org/2004/02/skos/core#hiddenLabel", True)
        traced = trace_names([MislabeledName(use, (shown, secret), "stored_otherwise")])
        assert traced["nwb"]["stored"] == ["NWB (TV)"]

    def test_a_hidden_label_is_never_in_the_other_class_hint(self) -> None:
        use = LabelUse(_EX + "genreLabel", "Gala", "equals", _EX + "Genre")
        shown = LabelMatch("http://x/1", "Gala", "", 0, _EX + "topicLabel", False, _EX + "Topic")
        secret = LabelMatch(
            "http://x/2", "gala", "", 0, "http://www.w3.org/2004/02/skos/core#hiddenLabel", True, _EX + "Topic"
        )
        hint = MislabeledName(use, (shown, secret), "other_class").hint()
        assert "http://x/1" in hint and "http://x/2" not in hint
